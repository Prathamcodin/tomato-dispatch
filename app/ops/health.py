"""Is anything wrong that somebody should get up for? One list of checks, used by GET /api/ops/health, GET /metrics and
the watchdog (app/watch.py). What to do about each one is in docs/RUNBOOK.md, under the same name."""

import asyncio
import os
import shutil
import socket
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
from sqlalchemy import text

from app.core import keys
from app.core.config import settings
from app.core.db import ping, read_session_factory
from app.core.redis import get_redis
from app.dispatch import queue

WORKER_SILENT_SECONDS = 15  # a living worker asks for jobs every second
QUEUE_SLOW_SECONDS = 10
STUCK_MINUTES = 10
DISK_FREE_SHARE = 0.10
CHECK_TIMEOUT = 8


@dataclass(frozen=True)
class Problem:
    code: str
    message: str
    critical: bool = True


# Every rule the database already enforces, asked the other way round: if one of these is ever not zero, something wrote
# around the rules. Test orders are counted too: a broken rule is a broken rule.
RULES = text(
    """
    SELECT
      (SELECT count(*) FROM (SELECT 1 FROM offers WHERE status = 'ACCEPTED' AND created_at > now() - interval '24 hours'
                             GROUP BY order_id HAVING count(*) > 1) twice) AS orders_accepted_twice,
      (SELECT count(*) FROM riders WHERE active_orders > capacity) AS riders_over_capacity,
      (SELECT count(*) FROM riders r FULL JOIN
         (SELECT rider_id, count(*) AS n FROM orders  -- the open orders have an index of their own: the history is never read
          WHERE status NOT IN ('DELIVERED', 'CANCELLED') AND status IN ('READY', 'PICKED_UP') AND rider_id IS NOT NULL
          GROUP BY rider_id) o ON o.rider_id = r.id
       WHERE coalesce(r.active_orders, 0) <> coalesce(o.n, 0)) AS riders_with_a_wrong_load
    """
)
# Orders the customer has paid for and nobody does anything about. Real ones only: an abandoned test run leaves orders behind
# that nobody will ever collect.
STUCK = text(
    """
    SELECT
      (SELECT count(*) FROM orders WHERE status = 'READY' AND rider_id IS NULL AND fleet IS NULL
         AND ready_at < now() - make_interval(mins => :minutes)) AS no_rider,
      (SELECT count(*) FROM orders WHERE status = 'PLACED' AND payment_status = 'PAID' AND fleet IS NULL
         AND paid_at < now() - make_interval(mins => :minutes)) AS not_confirmed
    """
)


async def _rules() -> list[Problem]:
    async with read_session_factory()() as session:
        broken = {name: n for name, n in (await session.execute(RULES)).one()._mapping.items() if n}
        stuck = (await session.execute(STUCK, {"minutes": STUCK_MINUTES})).one()
    problems = []
    if broken:
        problems.append(Problem("RULE_BROKEN", ", ".join(f"{name.replace('_', ' ')}: {n}" for name, n in broken.items())))
    if any(stuck):
        what = f"{stuck.no_rider} orders ready without a rider, {stuck.not_confirmed} paid but not confirmed"
        problems.append(Problem("ORDERS_STUCK", f"Nothing has happened for {STUCK_MINUTES} minutes: {what}", critical=False))
    return problems


async def workers_alive(host: str = "") -> int:
    """Dispatch workers that asked for a job a moment ago: all of them, or those on one host."""
    redis = get_redis()
    if not await redis.exists(keys.DISPATCH_STREAM):
        return 0
    groups = [group["name"] for group in await redis.xinfo_groups(keys.DISPATCH_STREAM)]
    if keys.DISPATCH_GROUP not in groups:
        return 0
    consumers = await redis.xinfo_consumers(keys.DISPATCH_STREAM, keys.DISPATCH_GROUP)
    return sum(worker["idle"] < WORKER_SILENT_SECONDS * 1000 and worker["name"].startswith(host) for worker in consumers)


async def _dispatch() -> list[Problem]:
    problems = []
    if not await workers_alive():
        problems.append(Problem("NO_WORKER", "No dispatch worker is running: orders get no riders"))
    waiting = (await queue.stats(get_redis()))["oldest_queued_seconds"]
    if waiting > QUEUE_SLOW_SECONDS:
        problems.append(Problem("DISPATCH_SLOW", f"An order has been waiting {waiting:.0f} s for a dispatch worker"))
    return problems


def _age_hours(path: Path) -> float | None:
    try:
        return (time.time() - path.stat().st_mtime) / 3600
    except OSError:
        return None


async def _backups() -> list[Problem]:
    if not settings.backup_dir:
        return []
    folder = Path(settings.backup_dir)
    problems = []
    # Both files are touched by deploy/backup.sh, each only after its step succeeded.
    for name, code, limit, what in (
        ("last-backup", "BACKUP_OLD", settings.backup_max_age_hours, "backup"),
        ("last-restore-test", "RESTORE_UNTESTED", 49.0, "test restore"),
        *((("last-upload", "BACKUP_NOT_COPIED", settings.backup_max_age_hours, "copy of a backup to another place"),)
          if settings.backup_upload_url else ()),
    ):  # fmt: skip
        age = await asyncio.to_thread(_age_hours, folder / name)
        if age is None or age > limit:
            problems.append(Problem(code, f"The last good {what} was " + ("never" if age is None else f"{age:.0f} hours ago")))
    return problems


async def _disk() -> list[Problem]:
    usage = await asyncio.to_thread(shutil.disk_usage, settings.backup_dir or os.getcwd())
    share = usage.free / usage.total
    return [Problem("DISK_FULL", f"Only {share:.1%} of the disk is free")] if share < DISK_FREE_SHARE else []


async def _reachable(code: str, what: str, ask: Callable[[], Awaitable[object]]) -> list[Problem]:
    try:
        async with asyncio.timeout(CHECK_TIMEOUT):
            await ask()
    except Exception as exc:
        return [Problem(code, f"{what} does not answer ({type(exc).__name__})")]
    return []


async def find_problems() -> list[Problem]:
    """Everything that is wrong now. A store that is away is reported once, not again by every check that needs it."""
    database, redis = await asyncio.gather(
        _reachable("DATABASE_DOWN", "PostgreSQL", ping), _reachable("REDIS_DOWN", "Redis", lambda: get_redis().ping())
    )
    checks = [_backups(), _disk()]
    checks += [] if database else [_rules()]
    checks += [] if redis else [_dispatch()]
    found = database + redis
    for result in await asyncio.gather(*(asyncio.wait_for(check, CHECK_TIMEOUT) for check in checks), return_exceptions=True):
        if isinstance(result, BaseException):
            found.append(Problem("CHECK_FAILED", f"A health check broke off: {type(result).__name__}", critical=False))
        else:
            found += result
    return found


async def ready(client: httpx.AsyncClient) -> bool:
    """Does all of this container work? An update asks before it lets the new version have the customers. The API alone
    says too little: it may answer while the dispatch worker beside it crashes again and again."""
    try:
        (await client.get(f"{settings.watch_api_url}/readyz")).raise_for_status()
    except httpx.HTTPError:
        return False
    # start.sh tells only the API that the worker is a process of its own. Here it is still what the server's .env says.
    return settings.worker_mode != "embedded" or await workers_alive(f"{socket.gethostname()}-") > 0


async def _ready() -> bool:
    async with httpx.AsyncClient(timeout=5) as client:
        return await ready(client)


if __name__ == "__main__":  # for deploy/tomato.sh: what is wrong, or with "ready" only yes or no
    if sys.argv[1:] == ["ready"]:
        sys.exit(not asyncio.run(_ready()))
    print("\n".join(f"{p.code}: {p.message}" for p in asyncio.run(find_problems())) or "Nothing is wrong.")
