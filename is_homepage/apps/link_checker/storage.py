"""Private run storage shared by the Wagtail views and scan command."""

import fcntl
import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings

RUN_NAME = re.compile(r"[0-9]{8}T[0-9]{12}Z")
RUN_HISTORY_LIMIT = 10


def root():
    """Resolve the private directory without creating it on read-only requests."""
    configured = os.environ.get("LINK_CHECKER_STORAGE")
    return Path(configured) if configured else Path(settings.BASE_DIR) / ".link-audits"


def run_path(directory, name):
    """Return an existing run directory for a valid timestamp ID."""
    if not RUN_NAME.fullmatch(name):
        return None
    run = directory / name
    return run if not run.is_symlink() and run.is_dir() else None


def saved_runs(directory):
    """List the existing run directories, newest first."""
    return [
        run for entry in sorted(directory.glob("*"), reverse=True)
        if (run := run_path(directory, entry.name)) is not None
    ]


def acquire_scan_lock(directory):
    """Lock the scanner until the last copy of the returned file handle closes."""
    lock = (directory / ".lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        raise
    return lock


def scan_active(directory):
    """Tell the admin whether a worker still holds the scan lock."""
    try:
        with acquire_scan_lock(directory):
            return False
    except BlockingIOError:
        return True
    except FileNotFoundError:
        return False


def reserve_run(directory, logger):
    """Make room before creating a run. The caller must hold the scan lock."""
    cleanup(directory, logger, keep=RUN_HISTORY_LIMIT - 1)
    if len(saved_runs(directory)) >= RUN_HISTORY_LIMIT:
        raise OSError("Could not make room for a new scan. Check the report storage.")
    run = directory / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    run.mkdir(mode=0o700)
    return run


def publish(path, data):
    """Replace a JSON file atomically so concurrent readers see a whole snapshot."""
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data), encoding="utf-8")
    temporary.replace(path)


def record_failure(run, message, *, state="Failed"):
    publish(run / "report.json", {
        "state": state,
        "results": [],
        "pending": 0,
        "error": message,
    })


def cleanup(directory, logger, keep=RUN_HISTORY_LIMIT, *, preserve=()):
    """Keep the newest run folders, including runs with no final report.

    The caller holds the scan lock and passes the active run in preserve.
    """
    runs = saved_runs(directory)
    protected = set(preserve)
    removable = [run for run in reversed(runs) if run not in protected]
    excess = max(0, len(runs) - keep)

    for run in removable[:excess]:
        try:
            shutil.rmtree(run)
            logger.info("Deleted old run %s", run.name)
        except FileNotFoundError:
            continue
        except OSError:
            logger.exception("Could not remove old run %s", run.name)
