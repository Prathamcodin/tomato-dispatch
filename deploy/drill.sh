#!/bin/bash
# A fire drill for the server setup, on containers and a copy of the code that are thrown away afterwards. It checks:
#   1. installing works, and a backup is made and restored as a test by itself
#   2. each backup is copied to another place, and two at the same time do not damage each other
#   3. backups never fill the disk, which would stop the database
#   4. orders lost from the database come back with a restore, even from the oldest backup, and the app goes on working
#   5. an update whose dispatch worker is broken is thrown away, although its API answers and it had changed the database
#      already, and nobody notices. So is one with a mistake in the Caddyfile, which would only show at the next restart
#   6. a good update does not have to wait for a slow backup, can be cut off in the middle and repeated, and rolled back, and
#      nobody notices that either
#   7. when the app stops, somebody gets a message, and another one when it is back
# usage: bash deploy/drill.sh     (needs docker, git and python with httpx; 10 to 15 minutes; GitHub runs it on every push)
set -euo pipefail
SOURCE=$(cd "$(dirname "$0")/.." && pwd); PYTHON=${PYTHON:-python3}
WORK=$(mktemp -d); SERVER=$WORK/server
export COMPOSE_PROJECT_NAME=tomato-drill COMPOSE_EXTRA=$WORK/extra.yml ENV_FILE=$SERVER/deploy/.env YES=1 PATIENCE=${PATIENCE:-120}
PORT=${PORT:-8190}
if command -v cygpath > /dev/null; then COMPOSE_EXTRA=$(cygpath -m "$COMPOSE_EXTRA"); ENV_FILE=$(cygpath -m "$ENV_FILE"); fi
tomato() { "$SERVER/deploy/tomato.sh" "$@"; } # directly, like setup.sh: it has to be executable in git
dc() { docker compose -f "$(cd "$SERVER/deploy" && { pwd -W 2> /dev/null || pwd; })/compose.yml" -f "$COMPOSE_EXTRA" --env-file "$ENV_FILE" "$@"; }
step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
fail() { echo "FAIL: $*"; dc ps -a || true; dc logs --tail 15 app app-beside watch backup || true; exit 1; }
cleanup() { [ -z "${asking:-}" ] || kill "$asking" 2> /dev/null || true; dc --profile update down -v --remove-orphans > /dev/null 2>&1 || true; echo "(the copy is in $WORK)"; }
trap cleanup EXIT
orders() { dc exec -T postgres psql -U tomato -XAtc "SELECT count(*) FROM orders" | tr -d '\r'; }
smoke() { "$PYTHON" "$SOURCE/scripts/smoke.py" --base-url "http://localhost:$PORT" > "$WORK/smoke.log" 2>&1 || { tail -5 "$WORK/smoke.log"; fail "an order does not go through"; }; }
# Somebody asks twice a second whether the app is there, through Caddy like everybody else. They sit in a container beside it:
# Docker Desktop loses requests from outside for some seconds when the disk is busy, and that says nothing about our server.
ask() {
  dc exec -T receiver sh -c 'touch /tmp/asking; while [ -e /tmp/asking ]; do
    why=$(wget -q -T 5 -O /dev/null http://caddy/healthz 2>&1) || echo "$(date +%T) $why"; sleep 0.5; done' < /dev/null > "$WORK/asked.log" &
  asking=$!; began=$SECONDS
}
answered() { # <what happened>: always?
  dc exec -T receiver sh -c 'rm /tmp/asking'; wait "$asking"; asking=
  if [ -s "$WORK/asked.log" ]; then cat "$WORK/asked.log"; fail "$1: $(wc -l < "$WORK/asked.log") times nobody answered"; fi
  [ -z "$(dc ps -aq app-beside)" ] || fail "$1: a second app is still there"
  echo "$1 in $((SECONDS - began)) s, and every question was answered meanwhile"
}
received() { dc exec -T receiver sh -c 'cat /tmp/received' 2> /dev/null; }
wait_for() { # <words> <seconds>
  for _ in $(seq "$2"); do if grep -q "$1" <<< "$(received)"; then return 0; fi; sleep 1; done
  fail "nobody was told: $1"
}
migration() { # <revision> <the one before> <column that it adds to the orders>
  printf 'from alembic import op\nrevision = "%s"\ndown_revision = "%s"\ndef upgrade():\n    op.execute("ALTER TABLE orders ADD COLUMN %s int")\ndef downgrade():\n    pass\n' "$@" > "$SOURCE_COPY/migrations/versions/$1_drill.py"
  git -C "$SOURCE_COPY" add -A 2> /dev/null
}
commit() { git -C "$SOURCE_COPY" -c user.name=drill -c user.email=drill@example.invalid commit -qam "$1"; }

step "0  A copy of the code, with a GitHub of its own"
SOURCE_COPY=$WORK/github
# (--ignore-failed-read: a file that was moved and is not committed yet is still on git's list)
mkdir "$SOURCE_COPY"; (cd "$SOURCE" && git ls-files -z --cached --others --exclude-standard | tar --null --ignore-failed-read -cf - -T - ) | tar -xf - -C "$SOURCE_COPY"
git -C "$SOURCE_COPY" init -q -b main; git -C "$SOURCE_COPY" config core.autocrlf false; git -C "$SOURCE_COPY" add -A 2> /dev/null; commit "the version of today"
git -c core.autocrlf=false clone -q "$SOURCE_COPY" "$SERVER"
cat > "$ENV_FILE" <<END
SITE=:80
POSTGRES_PASSWORD=drill-only
JWT_SECRET=drill-only-0123456789-0123456789-0123456789
ADMIN_EMAIL=drill@example.invalid
ADMIN_PASSWORD=drill-only-password
EVAL_MODE=true
WEBHOOK_SECRET=whsec_aiopen_r2_test
HTTP_PORT=$PORT
HTTPS_PORT=$((PORT + 1))
ALERT_URL=http://receiver:9000/alerts
BACKUP_UPLOAD_URL=http://receiver:9000/backups?sig=secret
END
cat > "$COMPOSE_EXTRA" <<'END'
services:
  receiver: # stands in for ntfy.sh and for the storage somewhere else
    image: python:3.12-alpine
    init: true
    command:
      - python
      - -c
      - |
        from http.server import BaseHTTPRequestHandler, HTTPServer
        class Receiver(BaseHTTPRequestHandler):
            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                said = f"backup {self.path} {len(body)} bytes" if self.path.startswith("/backups") else body.decode()
                print(said, file=open("/tmp/received", "a"), flush=True)
                self.send_response(201); self.end_headers()
            do_POST = do_PUT = answer
        HTTPServer(("", 9000), Receiver).serve_forever()
END

step "1  Install"
tomato update || fail "it does not come up"
smoke; for _ in $(seq 60); do if dc exec -T backup sh -c 'test -f /backups/last-restore-test'; then tested=yes; break; fi; sleep 1; done
[ -n "${tested:-}" ] || fail "the first backup was not tried out"
echo "orders go through, and the first backup was restored as a test"

step "2  Backup, copied to another place"
smoke; before=$(orders); tomato backup
received | grep "^backup /backups/tomato-.*[1-9][0-9]* bytes" | tail -1 || fail "the copy did not arrive"
if grep -q "sig=" <<< "$(dc logs backup 2>&1)"; then fail "the log shows the secret address"; fi
# Somebody makes one by hand while the hourly one is still being written, and the data changes in between
both=$(MSYS_NO_PATHCONV=1 dc exec -T -e PGHOST=postgres -e PGUSER=tomato -e PGDATABASE=noise -e BACKUP_DIR=/tmp/two -e BACKUP_UPLOAD_URL= backup bash -s <<'END'
psql -d postgres -qXc "CREATE DATABASE noise"
psql -qXc "CREATE TABLE noise AS SELECT i, (SELECT string_agg(md5(random()::text || i || j), '') FROM generate_series(1, 30) j) FROM generate_series(1, 10000) i"
backup.sh once 1 & sleep 2; psql -qXc "DELETE FROM noise WHERE i = 1"; backup.sh once; wait
for file in /tmp/two/tomato-*.dump; do pg_restore -f /dev/null "$file" && echo complete; done
psql -d postgres -qXc "DROP DATABASE noise"; rm -r /tmp/two
END
) || true
[ "$(grep -c '^complete' <<< "$both")" = 2 ] || fail "two backups at the same time damaged each other: $both"
echo "two at the same time are both complete"

step "3  A disk that is nearly full"
on_a_small_disk() { # <megabytes> <how many>: a backup on a disk of that size, with that many old ones of 1 MB on it
  MSYS_NO_PATHCONV=1 docker run --rm --network tomato-drill_default --tmpfs "/backups:size=$1m" -e PGPASSWORD=drill-only tomato-drill-backup \
    bash -c "for day in \$(seq 11 $((10 + $2))); do head -c 1000000 /dev/urandom > /backups/tomato-202601\${day}T000000Z.dump; done; backup.sh once; ls -1 /backups" 2>&1
}
left=$(on_a_small_disk 11 10)
if [ "$(grep -c '^tomato-' <<< "$left")" != 8 ] || grep -q 20260111 <<< "$left" || ! grep -q 20260120 <<< "$left"; then fail "the oldest did not make room: $left"; fi
left=$(on_a_small_disk 3 2)
if [ "$(grep -c '^tomato-' <<< "$left")" != 2 ] || ! grep -q "ERROR: no room" <<< "$left"; then fail "it did not refuse to fill the disk: $left"; fi
echo "the oldest backups make room for a new one, and where there is no room it refuses"

step "4  Orders disappear, and come back"
# The oldest of many, which the next backup would tidy away: and there is one more backup just before a restore
file=tomato-20260101T000000Z.dump
dc exec -T backup sh -c "cp \$(ls -1 /backups/tomato-*.dump | tail -1) /backups/$file; for day in \$(seq -w 2 30); do echo > /backups/tomato-202601\${day}T000000Z.dump; done"
dc exec -T postgres psql -U tomato -qXc "TRUNCATE orders CASCADE"
[ "$(orders)" = 0 ] || fail "the drill could not delete the orders"
tomato restore "$file" || fail "the restore did not work"
[ "$(orders)" = "$before" ] || fail "$(orders) orders instead of $before"
smoke; echo "all $before orders are back, and new ones go through"

step "5  A broken update, which changes the database first"
head=$(dc exec -T app alembic heads 2> /dev/null | cut -d' ' -f1 | tr -d '\r')
migration d0d0d0d0d0d0 "$head" drill
cp "$SOURCE_COPY/app/worker.py" "$WORK/worker.py"
sed -i '1i raise RuntimeError("this version is broken on purpose")' "$SOURCE_COPY/app/worker.py"
commit "a broken version"
ask; if tomato update > "$WORK/update.log" 2>&1; then fail "a broken update counts as good"; fi
answered "tried and thrown away"
grep "The old version is running again" "$WORK/update.log" || { tail -20 "$WORK/update.log"; fail "it did not go back"; }
grep -q "broken on purpose" "$WORK/update.log" || fail "it does not say what was wrong"
[ "$(git -C "$SERVER" log -1 --format=%s)" = "the version of today" ] || fail "the wrong version is running"
dc exec -T postgres psql -U tomato -XAtc "SELECT count(drill) FROM orders" > /dev/null || fail "the drill's migration did not run, so this proved nothing"
smoke; echo "orders go through, with the database one step ahead"
cp "$WORK/worker.py" "$SOURCE_COPY/app/worker.py"; cp "$SOURCE_COPY/deploy/Caddyfile" "$WORK/Caddyfile"
echo "} one bracket too many" >> "$SOURCE_COPY/deploy/Caddyfile"; commit "a broken Caddyfile"
ask; if tomato update > "$WORK/update.log" 2>&1; then fail "a broken Caddyfile counts as good"; fi
answered "a broken Caddyfile, thrown away"
grep "The old version is running again" "$WORK/update.log" || { tail -20 "$WORK/update.log"; fail "it did not go back"; }

step "6  A good update while a slow backup is under way, cut off, repeated, and back again"
cp "$WORK/Caddyfile" "$SOURCE_COPY/deploy/Caddyfile"; migration d1d1d1d1d1d1 d0d0d0d0d0d0 drill_again; commit "a good version"
# Like pg_dump: holds on to a table until the last row is written, which takes hours here
dc exec -d backup sh -c "psql -h postgres -U tomato -c 'BEGIN; LOCK orders IN ACCESS SHARE MODE; COPY (SELECT repeat(md5(i::text), 100) FROM generate_series(1, 100000000) i) TO STDOUT' | pv -q -L 10k > /dev/null"
sleep 2; readers() { dc exec -T postgres psql -U tomato -XAtc "SELECT count(*) FROM pg_stat_activity WHERE query LIKE 'BEGIN; LOCK orders%'" | tr -d '\r'; }
[ "$(readers)" = 1 ] || fail "the slow backup did not start, so this would prove nothing"
# The connection to the server breaks at the worst moment: two versions are running, and Caddy asks the new one
ask; "$SERVER/deploy/tomato.sh" update > "$WORK/update.log" 2>&1 & cut=$!
for _ in $(seq 240); do if dc exec -T caddy sh -c 'test -f /tmp/beside' 2> /dev/null; then beside=yes; break; fi; sleep 0.5; done
kill -9 $cut; [ -n "${beside:-}" ] || { tail -20 "$WORK/update.log"; fail "the new version never started beside the old one"; }
smoke; echo "cut off in the middle, and orders go through"
tomato update > "$WORK/update.log" 2>&1 || { tail -20 "$WORK/update.log"; fail "a good update did not work"; }
answered "updated"; [ "$(git -C "$SERVER" log -1 --format=%s)" = "a good version" ] || fail "the wrong version is running"
dc exec -T postgres psql -U tomato -XAtc "SELECT count(drill_again) FROM orders" > /dev/null || fail "its migration did not run"
smoke
ask; tomato rollback > "$WORK/update.log" 2>&1 || { tail -20 "$WORK/update.log"; fail "the rollback did not work"; }
answered "rolled back"; [ "$(git -C "$SERVER" log -1 --format=%s)" = "the version of today" ] || fail "it went back to the wrong version"
smoke; echo "both ways, orders go through"

step "7  The app stops"
dc stop app > /dev/null 2>&1; wait_for "PROBLEM API_DOWN" 100; echo "a message arrived"
dc start app > /dev/null 2>&1; wait_for "OK again: API_DOWN" 240; echo "and one that it is back"
grep -v "^backup" <<< "$(received)" || true
step "DRILL PASSED"
