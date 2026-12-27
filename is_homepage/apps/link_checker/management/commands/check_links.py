import argparse
import fcntl
import logging
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from ...runtime import deployed_scan_origin, http_origin, scan_available
from ...storage import acquire_scan_lock, reserve_run, root, run_path
from ...worker import scan, supervise

DEFAULT_ORIGIN = "http://localhost:8000"
DEFAULT_LIMIT = 1000
DEFAULT_TIMEOUT_SECONDS = 3600


def _scan_timeout():
    try:
        timeout = int(os.environ.get("LINK_CHECKER_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS))
        if not 0 < timeout <= 2**31 - 1:
            raise ValueError
        return timeout
    except ValueError as error:
        raise CommandError("LINK_CHECKER_TIMEOUT_SECONDS must be a positive number of seconds") from error


def _scan_origin(origin):
    try:
        configured_origin = origin or os.environ.get("LINK_CHECKER_ORIGIN")
        if configured_origin or settings.DEBUG:
            return http_origin(configured_origin or DEFAULT_ORIGIN)
        return deployed_scan_origin()
    except ValueError as error:
        raise CommandError(str(error)) from error


def _adopt_lock(directory, descriptor):
    try:
        if descriptor < 3 or not os.path.samestat(os.fstat(descriptor), (directory / ".lock").stat()):
            raise ValueError
        lock = os.fdopen(descriptor, "a")
    except (OSError, ValueError) as error:
        raise CommandError("Invalid inherited link scan lock") from error

    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        lock.close()
        raise CommandError("Could not adopt the inherited link scan lock") from error
    return lock


def _scan_lock(directory, descriptor):
    if descriptor is not None:
        return _adopt_lock(directory, descriptor)
    try:
        return acquire_scan_lock(directory)
    except BlockingIOError as error:
        raise CommandError("A link scan is already running") from error



class Command(BaseCommand):
    help = "Check public links and save a report for Wagtail."

    def add_arguments(self, parser):
        parser.add_argument("--crawl-only", action="store_true", help=argparse.SUPPRESS)
        parser.add_argument("--lock-fd", type=int, help=argparse.SUPPRESS)
        parser.add_argument("--run-id", help="Existing run reserved by the Wagtail admin.")
        parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
        parser.add_argument(
            "--origin",
            help=f"Wagtail origin. Defaults to LINK_CHECKER_ORIGIN or {DEFAULT_ORIGIN}.",
        )

    def handle(self, *args, **options):
        limit = options["limit"]
        if limit < 1:
            raise CommandError("--limit must be positive")

        timeout = _scan_timeout()
        origin = _scan_origin(options["origin"])
        directory = root()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        run_id = options["run_id"]
        run = run_path(directory, run_id) if run_id else None
        if run_id and run is None:
            raise CommandError("Run is unavailable")

        if not scan_available():
            raise CommandError("The Link Checker proxy is unavailable.")

        if options["crawl_only"]:
            if run is None:
                raise CommandError("A reserved run is required")
            scan(run, origin, limit)
            return

        with _scan_lock(directory, options["lock_fd"]):
            self._run_locked(directory, run, origin, limit, timeout)

    def _run_locked(self, directory, run, origin, limit, timeout):
        if run and (not run.is_dir() or (run / "report.json").exists()):
            raise CommandError("Run is unavailable")

        if run is None:
            try:
                run = reserve_run(directory, logging.getLogger("link_checker.cleanup"))
            except OSError as error:
                raise CommandError(str(error)) from error
        self.stdout.write(run.name)
        supervise(run, origin, limit, timeout)
