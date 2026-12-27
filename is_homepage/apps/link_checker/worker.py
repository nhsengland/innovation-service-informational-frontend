"""Run and supervise the isolated link crawler."""

import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

import psutil
from django.conf import settings
from django.core.management.base import CommandError

from .crawler import crawl
from .storage import publish, record_failure


def supervise(run, origin, limit, timeout):
    """Wait for the isolated crawler and ensure it leaves a report."""
    browser_temp = run / "browser-temp"
    browser_temp.mkdir(mode=0o700)
    with (run / "crawl.log").open("a", encoding="utf-8") as log:
        try:
            status = _run_worker(run, origin, limit, timeout, browser_temp, log)
        except OSError as error:
            record_failure(run, "Could not start the scan worker. See the run log.")
            print(error, file=log)
            raise CommandError("Could not start the scan worker") from error
        finally:
            try:
                shutil.rmtree(browser_temp)
            except OSError as error:
                print(f"Could not remove temporary browser files: {error}", file=log)

    if status is None:
        return
    if not (run / "report.json").is_file():
        record_failure(run, "The scan worker stopped without a report. See the run log.")
        _discard_screenshots(run, logging.getLogger("link_checker"))
    if status:
        raise CommandError("Scan failed. See the run log for details.")


def _run_worker(run, origin, limit, timeout, browser_temp, log):
    command = [
        sys.executable, str(Path(settings.BASE_DIR) / "manage.py"), "check_links",
        "--crawl-only", "--run-id", run.name, "--origin", origin, "--limit", str(limit),
    ]
    with subprocess.Popen(
        command, cwd=settings.BASE_DIR, stdout=log, stderr=log,
        env={**os.environ, "TMPDIR": str(browser_temp.resolve())},
    ) as worker:
        try:
            return worker.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _abort_worker(worker, run, log, "Timed out", f"Scan stopped after {timeout} seconds.")
        except KeyboardInterrupt:
            _abort_worker(worker, run, log, "Cancelled", "Scan interrupted.")
    return None


def _abort_worker(worker, run, log, state, message):
    _stop_worker(worker)
    print(message, file=log)
    record_failure(run, message, state=state)
    _discard_screenshots(run, logging.getLogger("link_checker"))


def _stop_worker(worker):
    # Chromium may start a separate process group, so capture the entire descendant tree.
    try:
        parent = psutil.Process(worker.pid)
        children = parent.children()
        descendants = parent.children(recursive=True)
    except psutil.NoSuchProcess:
        return

    # Stop the Playwright driver first so it can close its browser normally.
    for process in [*children, parent]:
        try:
            process.terminate()
        except psutil.NoSuchProcess:
            pass
    _, remaining = psutil.wait_procs([*descendants, parent], timeout=3)
    for process in remaining:
        try:
            process.kill()
        except psutil.NoSuchProcess:
            pass


def scan(run, origin, limit):
    """Write browser progress and publish the finished crawl report."""
    logger = logging.Logger("link_checker", logging.DEBUG)
    handler = logging.FileHandler(run / "crawl.log", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    try:
        publish(run / "progress.json", {"stage": "Starting Chromium"})
        (run / "screenshots").mkdir()
        report = crawl(run, limit, logger, origin)
        publish(run / "report.json", report)
    except Exception as error:
        logger.exception("Scan failed")
        message = "Scan failed. See the run log for details."
        record_failure(run, message)
        _discard_screenshots(run, logger)
        raise CommandError(message) from error
    finally:
        handler.close()


def _discard_screenshots(run, logger):
    try:
        shutil.rmtree(run / "screenshots")
    except FileNotFoundError:
        pass
    except OSError:
        logger.exception("Could not remove incomplete screenshots")
