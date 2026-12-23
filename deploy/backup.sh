#!/bin/bash
# Backs up the database every BACKUP_EVERY_MINUTES, and proves once a day that a backup can really be restored.
#
#   backup.sh forever   what the backup container runs
#   backup.sh once [MB] one backup now, for example before an update (writing at most so many megabytes a second)
#   backup.sh test      restore the newest backup into a database beside the real one, compare, and delete it again
#
# Kept: the newest KEEP_NEWEST, and the last one of each of the last KEEP_DAYS days; fewer if the disk is short of room,
# because the database is on the same disk and a full one would stop it. With BACKUP_UPLOAD_URL (the address of
# an Azure Blob container with a write-only SAS token) each one is also copied away from this server.
# The files last-backup, last-restore-test and last-upload are touched after each success; app/ops/health.py looks at them.
set -uo pipefail
DIR=${BACKUP_DIR:-/backups}; EVERY=${BACKUP_EVERY_MINUTES:-60}; NEWEST=${KEEP_NEWEST:-24}; DAYS=${KEEP_DAYS:-7}
QUIET=${QUIET_HOUR_UTC:-22} # 22 UTC is half past three at night in India
# The hourly backups are slowed down to this many megabytes a second. At full speed one takes a whole processor inside
# PostgreSQL: with a month of orders that made every request wait a second or more, for a minute, in a rush.
RATE=${BACKUP_MB_PER_SECOND:-2}
export PGHOST=${PGHOST:-postgres} PGUSER=${PGUSER:-tomato} PGDATABASE=${PGDATABASE:-tomato}
TEST_DB=tomato_restore_test
umask 077

say() { echo "$(date -u +%FT%TZ) $*"; }
newest() { ls -1 "$DIR"/tomato-*.dump 2> /dev/null | tail -1; } # the names sort by time

upload() { # <file>
  [ -n "${BACKUP_UPLOAD_URL:-}" ] || return 0
  local base=${BACKUP_UPLOAD_URL%%\?*} query=${BACKUP_UPLOAD_URL#*\?}
  # The address is a secret: it goes to curl through a pipe, never onto the command line, and never into the log.
  if printf 'url = "%s/%s?%s"\n' "${base%/}" "$(basename "$1")" "$query" |
    curl -fsS --retry 3 --max-time 1800 -K - -H 'x-ms-blob-type: BlockBlob' -T "$1" > /dev/null 2>&1; then
    touch "$DIR/last-upload"; say "copied away"
  else say "ERROR: could not copy the backup away"; return 1; fi
}

prune() { # <newest> <days>: how many to keep of each. Never deleted: KEEP_FILE, which somebody is about to restore
  local keep file day days=""
  [ -n "$(newest)" ] || return 0
  keep=$(ls -1r "$DIR"/tomato-*.dump | head -n "$1")$'\n'"$DIR/${KEEP_FILE:-}"
  while read -r file; do
    day=$(basename "$file" | cut -c8-15)
    case " $days " in *" $day "*) continue ;; esac
    days="$days $day"; keep="$keep"$'\n'"$file"
    [ "$(wc -w <<< "$days")" -lt "$2" ] || break
  done < <(ls -1r "$DIR"/tomato-*.dump)
  while read -r file; do
    grep -qxF "$file" <<< "$keep" || rm -f -- "${file:?}"
  done < <(ls -1 "$DIR"/tomato-*.dump)
}

room() { # <kilobytes>: would that fit, with a tenth of the disk to spare?
  [ "$(df -Pk "$DIR" | awk -v need="$1" 'NR == 2 { print ($4 - need > $2 / 10) }')" = 1 ]
}

database_kb() { psql -XAtc "SELECT pg_database_size('$PGDATABASE') / 1024"; }

make_room() { # <kilobytes>: deletes backups earlier than planned if it has to, the hourly ones first
  local plan
  for plan in "$NEWEST $DAYS" "6 $DAYS" "3 $DAYS" "3 3" "2 1"; do
    prune ${plan% *} ${plan#* }
    if room "$1"; then return 0; fi
  done
  return 1
}

once() { # [megabytes a second]
  local file part need started=$SECONDS
  # About as large as the last one. Without a last one: a quarter of the database, and they are usually a seventh.
  if [ -n "$(newest)" ]; then need=$(du -k "$(newest)" | cut -f1); need=$((need * 6 / 5))
  else need=$(database_kb) || need=0; need=$((need / 4)); fi
  make_room "$need" || { say "ERROR: no room for a backup, the disk is nearly full"; return 1; }
  # Written under another name first: a file called .dump is always complete. And under a name of its own, because a backup
  # by hand, or before an update, may run beside the hourly one. zstd needs a fifth of gzip's processor time.
  file="$DIR/tomato-$(date -u +%Y%m%dT%H%M%SZ).dump"; part="$DIR/unfinished.$$"
  if pg_dump -Fc -Z zstd:3 | pv -q -L "${1:-1000}m" > "$part" && pg_restore --list "$part" > /dev/null && mv "$part" "$file"; then
    touch "$DIR/last-backup"; say "backup $(basename "$file"), $(du -h "$file" | cut -f1), $((SECONDS - started)) s"
  else rm -f "$part"; say "ERROR: the backup failed"; return 1; fi
  prune "$NEWEST" "$DAYS"
  upload "$file"
}

counts() { # <database>: rows that never disappear, so a backup can only have fewer of them than the database has now
  psql -d "$1" -XAtc "SELECT (SELECT count(*) FROM users), (SELECT count(*) FROM orders), (SELECT count(*) FROM payment_events)"
}

test_restore() {
  local file started=$SECONDS restored live i result
  file=$(newest); [ -n "$file" ] || { say "ERROR: there is no backup to try"; return 1; }
  room "$(database_kb)" || { say "ERROR: no room for a second copy of the database, so the backup could not be tried"; return 1; }
  psql -d postgres -qXc "DROP DATABASE IF EXISTS $TEST_DB" -c "CREATE DATABASE $TEST_DB" 2> /dev/null &&
    PGOPTIONS="-c maintenance_work_mem=256MB" pg_restore -d "$TEST_DB" --exit-on-error "$file" && restored=$(counts "$TEST_DB") && live=$(counts "$PGDATABASE")
  result=$?
  psql -d postgres -qXc "DROP DATABASE IF EXISTS $TEST_DB" 2> /dev/null
  [ $result = 0 ] || { say "ERROR: $(basename "$file") could not be restored"; return 1; }
  for i in 1 2 3; do
    if [ "$(cut -d'|' -f$i <<< "$restored")" -gt "$(cut -d'|' -f$i <<< "$live")" ]; then
      say "ERROR: the backup has rows the database lost: $restored, now $live"; return 1
    fi
  done
  touch "$DIR/last-restore-test"; say "restore test passed in $((SECONDS - started)) s: users|orders|payments $restored, now $live"
}

test_is_due() { # right after the installation, and then once a night: it is hard work for the disk
  [ -n "$(find "$DIR/last-restore-test" -mmin -2820 2> /dev/null)" ] || return 0 # never, or 47 hours ago
  [ $(( ($(date -u +%-H) - QUIET + 24) % 24 )) -le 1 ] && [ -z "$(find "$DIR/last-restore-test" -mmin -720)" ]
}

forever() {
  local database
  trap 'exit 0' TERM INT
  # Nothing else runs in this container yet, so these are left over from a stop in the middle
  rm -f "$DIR"/unfinished*
  for database in "$TEST_DB" "${PGDATABASE}_restoring"; do psql -d postgres -qXc "DROP DATABASE IF EXISTS $database" 2> /dev/null; done
  while :; do
    once "$RATE"
    if test_is_due; then test_restore; fi
    sleep $((EVERY * 60)) & wait $!
  done
}

mkdir -p "$DIR"; chmod 755 "$DIR" # the watchdog may see the names and dates; only root can read the backups themselves
case "${1:-}" in
  forever) forever ;;
  once) once "${2:-}" ;;
  test) test_restore ;;
  *) echo "usage: backup.sh forever | once [megabytes a second] | test"; exit 2 ;;
esac
