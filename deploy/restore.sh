#!/bin/bash
# Puts a backup in the place of the database. Use it through deploy/tomato.sh restore, which stops the app first.
#
#   restore.sh FILE.dump
#
# The backup is restored beside the live database and then takes its name, so if anything goes wrong on the way, nothing
# has changed. The database as it was is kept as tomato_before_restore until the next restore.
set -euo pipefail
export PGHOST=${PGHOST:-postgres} PGUSER=${PGUSER:-tomato}
DB=${PGDATABASE:-tomato}; NEW=${DB}_restoring; OLD=${DB}_before_restore; export PGDATABASE=postgres
FILE=${BACKUP_DIR:-/backups}/$(basename "${1:?which backup? see: ls /backups}")
[ -f "$FILE" ] || { echo "There is no $FILE"; exit 1; }
sql() { psql -qX -v ON_ERROR_STOP=1 -c "$1" > /dev/null; }

sql "DROP DATABASE IF EXISTS $NEW"
# There has to be room for a second database, with a tenth of the disk to spare: a full disk would stop PostgreSQL itself.
# A backup is about an eighth of its database. If the live one is larger than that, count with the live one.
need=$(($(du -k "$FILE" | cut -f1) * 8)); live=$(psql -XAtc "SELECT pg_database_size('$DB') / 1024")
if [ "$live" -gt "$need" ]; then need=$live; fi
df -Pk "$FILE" | awk -v need="$need" 'NR == 2 { exit !($4 - need > $2 / 10) }' || {
  echo "There is no room for a second database of about $((need / 1024)) MB. What can go: docs/RUNBOOK.md, DISK_FULL"; exit 1
}
trap 'sql "DROP DATABASE IF EXISTS $NEW"' ERR # half a copy is no use to anybody, and it takes up room
sql "CREATE DATABASE $NEW"
PGOPTIONS="-c maintenance_work_mem=256MB" pg_restore -d "$NEW" --exit-on-error "$FILE"
sql "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('$DB', '$OLD')"
sql "DROP DATABASE IF EXISTS $OLD"
sql "ALTER DATABASE $DB RENAME TO $OLD"
sql "ALTER DATABASE $NEW RENAME TO $DB" || { sql "ALTER DATABASE $OLD RENAME TO $DB"; exit 1; }
trap - ERR
psql -d "$DB" -XAtc "SELECT 'Restored: ' || count(*) || ' orders, the newest from ' || coalesce(max(created_at)::text, '-') FROM orders"
