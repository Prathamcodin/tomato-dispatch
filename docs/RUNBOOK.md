# Runbook: keeping it running

For whoever gets the alert. On the server, everything is one command: `sudo tomato status`, `logs`, `backup`, `restore`,
`update`, `rollback` (`deploy/tomato.sh`). **Start with `sudo tomato status`**: it shows what runs, what is wrong and which
backups there are. From outside, `GET /api/ops/health` (admin) gives the same list.

Installing, backups, restores, updates, rollbacks and the alert that the app is down are rehearsed by `deploy/drill.sh`, on
every push.

## Who tells you

| What | How |
|---|---|
| Something is wrong on the server | The watchdog (`app/watch.py`, a container of its own) looks every 30 s and sends a message to `ALERT_URL` when a problem is there twice in a row, again every 6 hours, and once when it has been away for two minutes |
| The whole server is gone | It cannot say so itself. Set `HEARTBEAT_URL` to a check at a free service such as healthchecks.io, which raises the alarm when the calls stop |
| Trends | `GET /metrics` in Prometheus format, with `METRICS_TOKEN` as the bearer token: requests by route and status, how long they take, the dispatch queue, riders online |

## What each alert means

**DATABASE_DOWN** Nothing can be ordered. `sudo tomato logs postgres`. It restarts by itself after a crash; if the disk is
full see DISK_FULL. Dispatch goes on by itself once it is back.

**REDIS_DOWN** Orders and payments still work. Pings and live tracking answer 503, and nobody gets offers. `sudo tomato logs
redis`. Nothing has to be repaired afterwards: positions come back with the next ping, waiting orders are found in Postgres.

**API_DOWN** `sudo tomato logs app`. After an update: `sudo tomato rollback`.

**NO_WORKER** The API works, but no order gets a rider. The worker restarts a second after a crash, so look for the reason it
crashes: `sudo tomato logs app`, logger `tomato.worker`.

**DISPATCH_SLOW** Orders wait for a worker, not for a rider. Look at `GET /api/ops/dispatch`: the stage with the largest p95
is where the time goes. If it is `in_queue`, add a worker (see below).

**ORDERS_STUCK** (warning) Paid for, and for ten minutes nothing has happened. `GET /api/ops/delays` lists them.
- *Ready without a rider:* `GET /api/orders/{id}/dispatch` tells in words who was asked and why nobody has it. Usually there really
  is no free rider, compare `GET /api/ops/surge`. If riders are free nearby, it is a bug: save the output of `/api/ops/dispatch`
  and restart the app. You have two hours: then the order is cancelled by itself, and what the customer paid is due back to them.
- *Not confirmed:* the restaurant does not look at its orders. Call it, or cancel them (`POST /api/orders/{id}/status`):
  what the customer paid is then listed as due back to them.

**RULE_BROKEN** An order accepted twice, a rider over capacity, or a load that does not match their orders. PostgreSQL refuses
the first two, so somebody changed data by hand, or a constraint is missing. Do not restart anything. Read the order's
`GET /api/orders/{id}/events` first.

**SERVER_ERRORS** `sudo tomato logs app`, and look for `"status": 500`. Each has a `request_id` that is on every other log line
of that request, and in the answer the caller got.

**BACKUP_OLD**, **BACKUP_NOT_COPIED**, **RESTORE_UNTESTED** `sudo tomato logs backup`. Usually the disk, or a storage address that
has expired. The app is fine, but fix it the same day.

**DISK_FULL** Logs are limited and backups make room by themselves, so it is the database, or something old. In this order:
old versions of the app (`sudo docker image prune`), the database as it was before the last restore (`sudo docker exec
tomato-prod-postgres-1 dropdb -U tomato tomato_before_restore`), a larger disk. Never delete the volumes `pgdata` or `backups`.

## Backups

Once an hour the whole database, kept for a day, and the last one of each day for a week. Every night at half past three
(India) the newest is restored into a database beside the real one, its rows are counted, and it is deleted again: a backup
nobody has restored is only a hope.

Two things keep them out of the way of the orders. They are written slowly, 2 MB a second: at full speed a backup takes a
whole processor, and in a rush requests had to wait for seconds. And they share the disk with PostgreSQL, which stops when it
is full, so when room gets short the oldest go early, and with no room at all there is no backup but an alert.

They are on the same disk as the database until `BACKUP_UPLOAD_URL` is set in `deploy/.env`. For Azure: a storage account, a
private container, and a SAS address for it with only *create* and *write*, so a stolen server cannot read or delete them.

**Putting one back:** `sudo tomato restore` for the newest, or with a file name. It asks first, stops the app, backs up what is
there, restores beside the live database and swaps the two at the end. The old one stays as `tomato_before_restore`. If the
disk has no room for a second database, it says so before it touches anything.

**What can be lost:** up to an hour of orders, if the disk dies. For a real city that is too much money: use a managed
PostgreSQL there, which can go back to any second and has a standby. Only `DATABASE_URL` changes.

**How large it gets**, measured with 1.5 million orders, which is a month at 50,000 a day:

| | |
|---|---|
| Database | 4.1 GB, and 140 MB more every day. More than half of it are the timelines (`order_events`) |
| One backup | 0.5 GB: 73 s by hand, 4 to 6 minutes at the hourly speed |
| Restoring it | 18 minutes on a test disk that managed 20 MB a second. Nearly all of it is the disk: a cloud disk is faster |

Worked out from that, a 64 GB disk holds about two months with all backups, and about five with only the newest two. Before that:
a larger disk, or delete the timelines of orders older than three months.

## Updates

`sudo tomato update` makes a backup, builds the new version and starts it **beside** the old one (`app-beside`), which goes on
serving. When the new one's API answers and its dispatch worker asks for jobs, Caddy sends everybody there, the old one
finishes its last answers and is replaced, and then everything is in its usual place again. No request fails. Live tracking
streams end with "restarting", and browsers open them again by themselves. A version that crashes three times, or is not ready
within three minutes, is thrown away before anybody has met it. `sudo tomato rollback` goes back later on, in the same way. If
an update is cut off in the middle, because you lost the connection for example, the app goes on working: run it again.

Still not in the evening rush: for a minute or two there are two apps, which takes 600 MB and at times a whole processor. And if
the update changes the settings of PostgreSQL, Redis or Caddy, those restart, which is a few seconds without an answer. An
hourly backup that is under way is stopped, because a migration would have to wait for it, and is made again afterwards.

The database is never moved back. **So a migration may only add things.** To remove a column: one release that no longer
uses it, and a later one that drops it.

## When it gets too small

In this order, because this is the order in which things fill up:

1. **CPU of the API**: a second server with the app, `WORKER_MODE=off`, behind a load balancer. The API keeps nothing in memory.
2. **Dispatch**: more workers (`python -m app.worker`), anywhere that reaches the same Postgres and Redis. They share the work.
3. **PostgreSQL**: its own machine, then a managed one. An app server with four processors uses up to 53 connections (11 for
   each API process, 9 for its worker); `deploy/compose.yml` allows 200.
4. **Redis** at about 4,000 pings a second (20,000 riders): one per zone of the city.

## Secrets

All in `deploy/.env`, which only root can read. To replace one: edit, then `sudo tomato update`.

- `JWT_SECRET`: everybody's access token stops working; apps get a new one with their refresh token, without a password.
- `ADMIN_PASSWORD`: a new one logs the admin out everywhere. `ADMIN_EMAIL`: a new one makes a new admin and locks the old
  account. An access token that somebody has already goes on working, for at most 12 hours: if it cannot wait, change
  `JWT_SECRET` as well.
- `WEBHOOK_SECRET`: change it at the payment provider at the same moment. Refused webhooks are repeated by the provider.
- `ALERT_URL`: whoever knows the ntfy topic can read the alerts. They never say anything about a person.
