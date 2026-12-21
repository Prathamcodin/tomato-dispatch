#!/bin/sh
# Container entry point for single-service hosting (Railway, Render, Fly).
# Migrations take a Postgres advisory lock, so several replicas starting together is safe.
set -e
alembic upgrade head
exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-8000}" \
  --proxy-headers \
  --forwarded-allow-ips "*" \
  --workers "${WEB_CONCURRENCY:-2}" \
  --timeout-keep-alive 75
