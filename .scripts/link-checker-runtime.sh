# Sourced by startup.sh when LINK_CHECKER_MANAGED_RUNTIME is enabled.
# App Service's existing Python deployment starts Gunicorn after provisioning.
install_link_checker_squid() (
    command -v squid >/dev/null 2>&1 && exit 0

    # Debian package hooks can start services. Only the loopback configuration
    # below should start Squid on the App Service instance.
    policy=/usr/sbin/policy-rc.d
    backup=$(mktemp -d) || exit 1
    if [ -e "$policy" ] || [ -L "$policy" ]; then
        if ! mv "$policy" "$backup/policy"; then
            rmdir "$backup"
            exit 1
        fi
    fi
    restore_service_policy() {
        rm -f "$policy"
        if [ -e "$backup/policy" ] || [ -L "$backup/policy" ]; then
            mv "$backup/policy" "$policy"
        fi
        rmdir "$backup"
    }
    trap restore_service_policy EXIT
    printf '#!/bin/sh\nexit 101\n' > "$policy" && chmod 755 "$policy" &&
        DEBIAN_FRONTEND=noninteractive apt-get -y install --no-install-recommends squid
)

link_checker_proxy_ready() {
    # Check that Squid denies a loopback destination before enabling external checks.
    python3 - "$1" <<'PY'
from http.client import HTTPConnection, HTTPException
import sys

connection = HTTPConnection(sys.argv[1], timeout=1)
try:
    connection.request("GET", "http://127.0.0.1/")
    response = connection.getresponse()
    squid_error = response.getheader("X-Squid-Error", "")
    if response.status != 403 or not squid_error.startswith("ERR_ACCESS_DENIED"):
        raise SystemExit(1)
except (HTTPException, OSError):
    raise SystemExit(1)
finally:
    connection.close()
PY
}

supervise_link_checker_proxy() {
    stop_link_checker_proxy() {
        if [ -n "${squid_pid:-}" ]; then
            kill "$squid_pid" 2>/dev/null
            wait "$squid_pid"
        fi
        rm -f "$1"
        exit
    }
    trap 'stop_link_checker_proxy "$1"' TERM INT

    # App Service starts Gunicorn directly, so keep Squid available in the background.
    while true; do
        squid -N -d 1 -f "$1" &
        squid_pid=$!
        wait "$squid_pid"
        squid_pid=
        echo "Link checker proxy stopped. Retrying in 5 seconds." >&2
        sleep 5
    done
}

start_link_checker_proxy() {
    proxy_address=127.0.0.1:3128
    config=$(mktemp /tmp/link-checker-squid.XXXXXX) || return 1
    if ! cat > "$config" <<EOF
http_port $proxy_address
include "$PWD/.scripts/link-checker-squid.rules.conf"
pid_filename none
cache_log /dev/null
access_log none
EOF
    then
        rm -f "$config"
        return 1
    fi
    # Squid needs to read this file after dropping root privileges.
    if ! chmod 644 "$config" || ! squid -k parse -f "$config"; then
        rm -f "$config"
        return 1
    fi

    supervise_link_checker_proxy "$config" </dev/null &
    supervisor_pid=$!
    for attempt in 1 2 3 4 5; do
        if link_checker_proxy_ready "$proxy_address"; then
            export LINK_CHECKER_EGRESS_PROXY="http://$proxy_address"
            return 0
        fi
        sleep 1
    done
    kill "$supervisor_pid" 2>/dev/null
    return 1
}

start_link_checker_runtime() {
    # /home keeps browser downloads and reports across App Service restarts.
    export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-/home/link-checker/browsers}"
    export LINK_CHECKER_STORAGE="${LINK_CHECKER_STORAGE:-/home/link-checker/runs}"
    mkdir -p "$PLAYWRIGHT_BROWSERS_PATH" "$LINK_CHECKER_STORAGE" || return 1
    python3 -m playwright install --with-deps --only-shell chromium || return 1
    install_link_checker_squid || return 1
    start_link_checker_proxy
}

start_link_checker_runtime || echo "Link checker provisioning failed. External checks are unavailable." >&2
