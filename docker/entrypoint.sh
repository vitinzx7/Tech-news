#!/bin/sh
# Container entrypoint. Migrations are a separate command, not something the
# API does on boot: with more than one replica (or a restart loop) concurrent
# `alembic upgrade head` runs would race on the same database.
set -eu

case "${1:-api}" in
  api)
    exec uvicorn app.main:create_app --factory \
      --host 0.0.0.0 --port 8000 \
      --proxy-headers --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-127.0.0.1}"
    ;;
  migrate)
    exec alembic upgrade head
    ;;
  *)
    exec "$@"
    ;;
esac
