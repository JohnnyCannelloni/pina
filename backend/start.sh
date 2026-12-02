#!/bin/sh
# the container's entry point (see the Dockerfile): migrate, then serve.
#
# migrating here keeps the whole deploy in the repo. if a migration fails,
# the app never starts, the health check fails, and the host keeps serving
# the previous version. with one instance, two migrations can't race.
set -e

alembic upgrade head

# one worker: the sync guard and the nominatim throttle live in one process.
# --proxy-headers: behind the host's proxy, trust x-forwarded-for/-proto for
# the client address and https. only safe because that proxy is the sole way in.
exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port "${PORT:-8080}" \
    --proxy-headers \
    --forwarded-allow-ips="*"
