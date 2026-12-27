#!/bin/sh

apt-get update
apt-get -y install libpango-1.0-0 libharfbuzz0b libpangoft2-1.0-0 libffi-dev libjpeg-dev libopenjp2-7-dev

# Cherry pick update folders for performance reasons when deploying
# More information here: https://docs.wagtail.org/en/stable/releases/3.0.html#upgrade-considerations-changes-affecting-all-projects
echo "Applying custom commands"
wagtail updatemodulepaths antenv/lib/python3.10/site-packages/wagtail/snippets/tests
wagtail updatemodulepaths antenv/lib/python3.10/site-packages/wagtail/tests
wagtail updatemodulepaths antenv/lib/python3.10/site-packages/wagtail_pdf_view
wagtail updatemodulepaths antenv/lib/python3.10/site-packages/wagtailnhsukfrontend
echo "Finished applying custom commands"

python3 manage.py collectstatic --clear --noinput
python3 manage.py compress

# Pilot the managed runtime only on the named dev App Service.
link_checker_default=0
if [ "${WEBSITE_SITE_NAME:-}" = "nhse-innovation-service-informational-dev" ]; then
  link_checker_default=1
fi

if [ "${LINK_CHECKER_MANAGED_RUNTIME:-$link_checker_default}" = "1" ]; then
  # Enable external checks only after the managed proxy passes its readiness check.
  unset LINK_CHECKER_EGRESS_PROXY
  if [ -r ./.scripts/link-checker-runtime.sh ]; then
    . ./.scripts/link-checker-runtime.sh
  else
    echo "Link checker runtime script is missing. External checks are unavailable." >&2
  fi
fi

exec gunicorn \
  --bind "0.0.0.0:${PORT:-8000}" \
  --workers "${GUNICORN_WORKERS:-10}" \
  --timeout "${GUNICORN_TIMEOUT:-60}" \
  --graceful-timeout "${GUNICORN_GRACEFUL_TIMEOUT:-30}" \
  --access-logfile - \
  --error-logfile - \
  is_homepage.wsgi:application
