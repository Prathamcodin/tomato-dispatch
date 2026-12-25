#!/bin/bash
# Everyday work on the server: sudo tomato COMMAND   (setup.sh links it to /usr/local/bin/tomato)
#
#   status          what runs, what is wrong, and which backups there are
#   logs [SERVICE]  follow the logs (app, watch, backup, postgres, redis, caddy)
#   backup          make a backup now
#   restore [FILE]  put a backup in the place of the database (without FILE: the newest)
#   update          the newest version from GitHub, without a break; one that does not come up is never used
#   ai-keys         type in the free Gemini and Groq keys for support (nothing is shown)
#   rollback        back to the version before the last update
set -euo pipefail
HERE=$(cd "$(dirname "$(readlink -f "$0")")" && pwd); ROOT=$(dirname "$HERE")
ENV_FILE=${ENV_FILE:-$HERE/.env}; PREVIOUS=$HERE/.previous-version
dc() { docker compose -f "$HERE/compose.yml" ${COMPOSE_EXTRA:+-f "$COMPOSE_EXTRA"} --env-file "$ENV_FILE" "$@"; }
say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

ready() { # <service>: do both the API and the dispatch worker in it work?
  local until=$((SECONDS + ${PATIENCE:-180}))
  while [ "$SECONDS" -lt "$until" ]; do
    if dc exec -T "$1" python -m app.ops.health ready > /dev/null 2>&1; then return 0; fi
    if [ "$(docker inspect -f '{{.RestartCount}}' "$(dc ps -aq "$1")" 2> /dev/null || echo 0)" -ge 3 ]; then echo "It crashes again and again."; return 1; fi
    sleep 1
  done
  return 1
}

version() { git --no-pager -C "$ROOT" log -1 --format='%h %s' "${1:-HEAD}"; }

alone() { # everybody asks app, and nothing runs beside it. Also after an update that was cut off in the middle
  dc exec -T caddy sh -c 'rm -f /tmp/beside' 2> /dev/null || true # there is no Caddy yet during the installation
  sleep 1; dc rm --stop --force app-beside
}

# The new version starts beside the old one, which serves everybody until the new one says that it works. So nobody waits for
# an update, and nobody ever meets a version that does not come up.
start() {
  local old said; old=$(dc ps -q app)
  dc build --quiet && dc build --quiet app-beside || return 1
  # A mistake in the Caddyfile would otherwise stay hidden until the server restarts, and then nobody gets through
  said=$(dc run --rm --no-deps -T --quiet-pull caddy sh -c 'caddy validate --config /etc/caddy/Caddyfile' 2>&1) || { echo "$said"; return 1; }
  # A backup under way reads every table until it is done, minutes later, and a migration would have to wait for it. The last
  # line starts it again.
  dc stop --timeout 1 backup
  dc up -d --quiet-pull postgres redis || return 1
  if [ -n "$old" ]; then
    alone; dc up -d --no-deps app-beside
    # While this file exists, Caddy asks app-beside (see Caddyfile). What is under way is finished where it began.
    if ! ready app-beside || ! dc exec -T caddy sh -c 'touch /tmp/beside'; then
      dc logs --tail 30 app-beside; alone; return 1
    fi
    sleep 2
  fi
  dc up -d --no-deps app
  ready app || return 1 # it just did, a moment ago, in the other place
  alone
  dc up -d --remove-orphans --quiet-pull
  # The Caddyfile may be a new one. If it is the one that Caddy already has, this does nothing.
  [ -z "$old" ] || dc exec -T caddy caddy reload --config - --adapter caddyfile < "$HERE/Caddyfile" > /dev/null 2>&1 ||
    echo "Caddy goes on with its old settings. See: $0 logs caddy"
}

go_back() { # <commit>: its code. The database stays as it is: migrations here only add things, so older code can use it
  git -C "$ROOT" checkout --quiet "$1"
  SKIP_MIGRATIONS=true start
}

update() {
  local before after older
  before=$(git -C "$ROOT" rev-parse HEAD); older=$(cat "$PREVIOUS" 2> /dev/null || true)
  git -C "$ROOT" fetch --quiet origin main
  after=$(git -C "$ROOT" rev-parse origin/main)
  if [ -n "$(dc ps -q backup 2> /dev/null)" ]; then
    say "Backup first"; dc exec -T backup backup.sh once || { echo "The backup failed, so there is no update."; exit 1; }
  fi
  # Written down first, so that rollback knows the way even after an update that was cut off in the middle
  [ "$before" = "$after" ] || printf %s "$before" > "$PREVIOUS"
  git -C "$ROOT" checkout --quiet -B main origin/main
  say "Starting $(version)"
  if start; then echo "It works."; return 0; fi
  [ "$before" != "$after" ] || { echo "It does not come up."; exit 1; }
  printf %s "$older" > "$PREVIOUS"
  say "It does not come up. Going back to $(version "$before")"
  if go_back "$before"; then echo "The old version is running again."; else echo "The old version does not come up either. See: $0 logs app"; fi
  exit 1
}

case "${1:-}" in
  status)
    dc ps --format 'table {{.Service}}\t{{.Status}}'; echo; version
    say "Problems"; dc exec -T watch python -m app.ops.health
    say "Backups"; dc exec -T backup sh -c 'ls -lh /backups | tail -8'
    ;;
  logs) dc logs -f --tail 100 ${2:+"$2"} ;;
  backup) dc exec -T backup backup.sh once ;;
  restore)
    file=${2:-$(dc exec -T backup sh -c 'ls -1 /backups/tomato-*.dump | tail -1' | tr -d '\r')}
    [ -n "$file" ] || { echo "There is no backup."; exit 1; }
    echo "This replaces the database by $(basename "$file"). Everything that happened after that backup is lost."
    if [ "${YES:-}" != 1 ]; then read -r -p "Type restore to go on: " answer < /dev/tty; [ "$answer" = restore ] || exit 1; fi
    alone; dc stop app watch
    # Every backup tidies up the old ones: not the one we are about to need
    dc exec -T -e KEEP_FILE="$(basename "$file")" backup backup.sh once || echo "(what is there now could not be backed up; it is kept as tomato_before_restore)"
    if ! dc exec -T backup restore.sh "$(basename "$file")"; then dc start app watch; echo "It did not work, so nothing has changed."; exit 1; fi
    # Redis remembers what was true before. Positions come back with the next pings, everything else from the database.
    dc exec -T redis redis-cli FLUSHALL > /dev/null
    dc start app; ready app; dc start watch; echo "The app is running again."
    ;;
  update) update ;;
  ai-keys)
    for name in GEMINI GROQ; do
      read -r -s -p "$name API key (nothing is shown; Enter leaves it as it is): " key < /dev/tty; echo
      [ -n "$key" ] || continue
      [[ "$key" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "That does not look like a key. Nothing was changed for $name."; continue; }
      new=$(mktemp "$HERE/.env.XXXXXX"); chmod 600 "$new"
      { grep -v "^${name}_API_KEY=" "$ENV_FILE" || true; echo "${name}_API_KEY=$key"; } > "$new"
      mv "$new" "$ENV_FILE"; echo "saved"
    done
    update # starts the app with them, without a break
    ;;
  rollback)
    [ -s "$PREVIOUS" ] || { echo "There is no version to go back to."; exit 1; }
    say "Going back to $(version "$(cat "$PREVIOUS")")"
    go_back "$(cat "$PREVIOUS")" && echo "It works. The next update brings the newest version back."
    ;;
  *) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
