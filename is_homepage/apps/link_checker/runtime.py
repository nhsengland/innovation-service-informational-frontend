"""Runtime configuration shared by the admin and worker."""

import os

from django.conf import settings


def scan_available():
    """Require a proxy for deployed scans while permitting local development."""
    return settings.DEBUG or bool(os.environ.get("LINK_CHECKER_EGRESS_PROXY"))
