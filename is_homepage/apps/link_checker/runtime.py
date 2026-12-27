"""Runtime configuration shared by the admin and worker."""

import os
from urllib.parse import urlsplit, urlunsplit

from django.conf import settings


def scan_available():
    """Require a proxy for deployed scans while permitting local development."""
    return settings.DEBUG or bool(os.environ.get("LINK_CHECKER_EGRESS_PROXY"))


def http_origin(url):
    """Normalize an HTTP URL to its scheme, host and effective port."""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
        raise ValueError("The scan requires an HTTP or HTTPS origin without credentials")
    hostname = parsed.hostname
    if ":" in hostname:
        hostname = f"[{hostname}]"
    port = parsed.port
    default_port = 443 if parsed.scheme == "https" else 80
    authority = f"{hostname}:{port}" if port is not None and port != default_port else hostname
    return urlunsplit((parsed.scheme, authority, "", "", ""))


def deployed_scan_origin():
    """Use the public site URL already supplied by Terraform for this environment."""
    configured = os.environ.get("LINK_CHECKER_ORIGIN")
    if configured:
        return http_origin(configured)

    # Terraform trusts the public site plus a wildcard Azure admin origin.
    public_origins = {
        http_origin(origin) for origin in settings.CSRF_TRUSTED_ORIGINS
        if origin.startswith("https://") and "*" not in origin
    }
    if len(public_origins) == 1:
        return public_origins.pop()
    raise ValueError("Configure LINK_CHECKER_ORIGIN with the public site URL.")


def request_scan_origin(request):
    if settings.DEBUG:
        return http_origin(request.build_absolute_uri("/"))
    return deployed_scan_origin()
