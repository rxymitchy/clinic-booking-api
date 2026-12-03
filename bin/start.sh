#!/usr/bin/env sh
# Container entrypoint: apply migrations, ensure demo data exists, start the app server.
set -e

python manage.py migrate --noinput
python manage.py seed_clinic
exec gunicorn config.wsgi:application \
    --bind "0.0.0.0:${PORT:-8000}" \
    --workers "${WEB_CONCURRENCY:-2}" \
    --access-logfile - \
    --timeout 30
