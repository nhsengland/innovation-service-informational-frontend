import json
import logging
import subprocess
import sys
from functools import wraps
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.http import FileResponse, Http404
from django.shortcuts import redirect, render
from django.urls import path, reverse
from django.views.decorators.http import require_POST
from wagtail import hooks
from wagtail.admin import messages
from wagtail.admin.viewsets.base import ViewSet

from .runtime import request_scan_origin, scan_available
from .storage import (
    acquire_scan_lock,
    publish,
    record_failure,
    reserve_run,
    root,
    run_path,
    saved_runs,
    scan_active,
)


RESULT_FILTERS = {
    "all": "All",
    "success": "Successful",
    "errors": "Errors",
    "skipped": "Skipped",
}
logger = logging.getLogger(__name__)


def superuser_only(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapped


def result_category(outcome):
    if outcome == "HTTP success":
        return "success"
    if outcome == "External check disabled" or "excluded" in outcome.lower():
        return "skipped"
    return "errors"


def read_run_data(run_directory, filename):
    try:
        return json.loads((run_directory / filename).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def group_results(results):
    groups = {key: [] for key in RESULT_FILTERS}
    for result in results:
        # Older reports used this outcome for a successful page awaiting screenshot review.
        if result["outcome"] == "Needs visual review":
            result = {**result, "outcome": "HTTP success"}
        groups["all"].append(result)
        groups[result_category(result["outcome"])].append(result)
    return groups


def report_url(run, result_filter):
    if result_filter == "all":
        return reverse("link_checker:report", args=[run])
    return reverse("link_checker:filtered_report", args=[run, result_filter])


def report_context(run, report, active_filter):
    groups = group_results(report["results"])
    if active_filter not in groups:
        active_filter = "all"
    filters = [
        {
            "label": label,
            "count": len(groups[key]),
            "url": report_url(run, key),
            "active": key == active_filter,
        }
        for key, label in RESULT_FILTERS.items()
    ]
    return {"results": groups[active_filter], "filters": filters}


@superuser_only
def report_page(request, run=None, result_filter="all"):
    directory = root()
    runs = [item.name for item in saved_runs(directory)]
    if run and run not in runs:
        raise Http404

    selected = run or (runs[0] if runs else None)
    context = {"runs": runs, "selected": selected, "scan_available": scan_available()}
    if selected:
        run_directory = directory / selected
        latest_scan_running = selected == runs[0] and scan_active(directory)
        report = read_run_data(run_directory, "report.json")
        if report:
            context["report"] = report
            context.update(report_context(selected, report, result_filter))
        else:
            context["progress"] = read_run_data(run_directory, "progress.json")
            context["scan_running"] = latest_scan_running
    return render(request, "link_checker/index.html", context)


def launch_scan(run, origin, lock):
    lock_fd = lock.fileno()
    command = [
        sys.executable,
        str(Path(settings.BASE_DIR) / "manage.py"),
        "check_links",
        "--origin", origin,
        "--run-id", run.name,
        "--lock-fd", str(lock_fd),
    ]
    try:
        with (run / "crawl.log").open("a", encoding="utf-8") as log:
            subprocess.Popen(
                command,
                cwd=settings.BASE_DIR,
                stdout=log,
                stderr=log,
                start_new_session=True,
                pass_fds=(lock_fd,),
            )
    except OSError as error:
        record_failure(run, str(error))


@require_POST
@superuser_only
def start(request):
    if not scan_available():
        messages.error(request, "The Link Checker proxy is unavailable.")
        return redirect("link_checker:index")
    try:
        origin = request_scan_origin(request)
    except ValueError as error:
        messages.error(request, str(error))
        return redirect("link_checker:index")
    directory = root()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        lock = acquire_scan_lock(directory)
    except BlockingIOError:
        messages.warning(request, "A link scan is already running.")
        return redirect("link_checker:index")

    with lock:
        try:
            run = reserve_run(directory, logger)
        except OSError as error:
            logger.exception("Could not reserve a link scan")
            messages.error(request, str(error))
            return redirect("link_checker:index")
        publish(run / "progress.json", {"stage": "Starting Chromium"})
        launch_scan(run, origin, lock)
    return redirect("link_checker:report", run=run.name)


@superuser_only
def artifact(request, run, name):
    run_directory = run_path(root(), run)
    if run_directory is None:
        raise Http404
    if name == "crawl.log":
        file = run_directory / name
        content_type = "text/plain"
    elif name.endswith(".jpg") and name[:-4].isascii() and name[:-4].isdigit():
        file = run_directory / "screenshots" / name
        content_type = "image/jpeg"
    else:
        raise Http404
    if file.is_symlink() or file.parent.is_symlink():
        raise Http404
    try:
        stream = file.open("rb")
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as error:
        raise Http404 from error
    return FileResponse(stream, content_type=content_type, as_attachment=name == "crawl.log")


class LinkCheckerViewSet(ViewSet):
    icon = "link"
    menu_label = "Link checker"
    add_to_admin_menu = True

    def get_urlpatterns(self):
        return [
            path("", report_page, name="index"),
            path("start/", start, name="start"),
            path("run/<str:run>/", report_page, name="report"),
            path("run/<str:run>/results/<str:result_filter>/", report_page, name="filtered_report"),
            path("run/<str:run>/files/<str:name>/", artifact, name="artifact"),
        ]


@hooks.register("register_admin_viewset")
def register_link_checker():
    return LinkCheckerViewSet("link_checker")


@hooks.register("construct_main_menu")
def hide_link_checker_menu(request, menu_items):
    if not request.user.is_superuser:
        menu_items[:] = [item for item in menu_items if item.name != "link-checker"]
