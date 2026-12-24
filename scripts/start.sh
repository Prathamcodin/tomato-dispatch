#!/bin/sh
# Container entry point for single-service hosting (Railway, Render, Fly): migrate, then run the API and the dispatch worker.
# Migrations take a Postgres advisory lock, so several replicas starting together is safe.
#
# The worker is a process of its own. Inside the API's process it would wait in line behind every request, so a busy API
# would mean late offers; this way the operating system gives it its share of the CPU whatever the API is doing.
# WORKER_MODE=embedded puts it back inside the API (one process less, about 100 MB), "off" or "separate" leaves it out.
set -e
# Going back to an older version: the database is ahead of it, which is fine, but alembic would refuse to start.
if [ "$SKIP_MIGRATIONS" != true ]; then alembic upgrade head; fi

if [ -z "$WEB_CONCURRENCY" ]; then # one API process per CPU we may use, at most four: about 170 MB (210 with a Claude key) and 10 connections each
  read -r quota period < /sys/fs/cgroup/cpu.max 2> /dev/null || quota=max
  if [ "$quota" = max ]; then cpus=$(nproc); else cpus=$(((quota + period / 2) / period)); fi
  if [ "$cpus" -gt 4 ]; then cpus=4; elif [ "$cpus" -lt 1 ]; then cpus=1; fi
  WEB_CONCURRENCY=$cpus
fi

worker=
if [ -z "$WORKER_MODE" ]; then
  export WORKER_MODE=separate
  # Should it ever die, it is back a second later. Jobs it was working on are taken over (see app/dispatch/worker.py).
  (
    trap 'kill -TERM "$child" 2> /dev/null; wait "$child"; exit 0' TERM
    while :; do
      python -m app.worker &
      child=$!
      wait "$child" || true
      sleep 1
    done
  ) &
  worker=$!
fi

# When the CPUs are busy, the dispatch worker goes first: a request may take a little longer, an offer may not. Measured with
# 150 orders ready at the same moment, two CPUs for everything: first offers 15% sooner, a rider's poll 0.1 s later.
nice -n "${API_NICE:-5}" uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-8000}" \
  --no-proxy-headers \
  --workers "$WEB_CONCURRENCY" \
  --timeout-keep-alive 75 &
api=$!

stop() { # both finish what they are doing: once this script ends, everything else in the container is killed
  kill -TERM "$api" $worker 2> /dev/null || true
  wait "$api" $worker || true
  exit 0
}
trap stop TERM INT
wait "$api" # without an API there is nothing left to serve: end, and let the host start us again
