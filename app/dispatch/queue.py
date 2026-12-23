"""The dispatch queue, and the lanes beside it. All of it is in Redis, and all of it can be lost: Postgres knows which
orders are READY and have nobody, and the worker finds any that got lost on the way (worker.recover_once).

  dispatch:jobs     the queue: "find a rider for this order". A Redis Stream, read by a consumer group
  dispatch:riders   riders who can take another order: why a waiting order is served the moment somebody frees up,
                    and not at its next retry

An order that needs somebody to look at it is always on one of these lists. On none of them, it was lost:

  dispatch:queued   it has a job waiting on the queue. Never two: an order that is here is not queued again
  dispatch:working  a worker is looking at it right now
  dispatch:delayed  the slow lane: its search went without a rider, and this is when to look again

Only orders that need a rider now are on the queue. Free riders and retries once were on it too:
- a hundred riders who came online together stood in front of new orders, and each of them searched for a rider for
  every order in sight. With twenty orders waiting and ten new ones, that was 340 searches, and a new order waited 1.6 s
  for its first offer. Now it is 60 searches, and 0.8 s: the orders that waited longer go first.
- on a busy evening, or after a test that was walked away from, hundreds of orders wait for riders, and looking for
  each of them again held up every new one.

What happens to a job when something goes wrong with its worker:
- Each job is delivered to one worker of the group at a time and acknowledged after it is handled. Redis remembers the
  ones in between. A worker that stood still for a while asks for those first, because it was most likely waiting for the
  next job, and Redis answered while it could not listen (read_jobs, again).
- If the worker died, the order counts as lost after ten seconds (drop_abandoned). The job itself is claimed by another
  worker after a minute (XAUTOCLAIM), and by then usually finds nothing left to do.
- Looking at an order twice is harmless: dispatching is idempotent (the order row lock and the
  one-pending-offer-per-order index make a second run a no-op).
"""

import time
import uuid

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.core import keys
from app.core.redis import LuaScript

ABANDONED_AFTER_SECONDS = 10.0  # looking at an order takes milliseconds: a worker that has had one for so long is dead
RIDERS_AT_ONCE = 25
RETRIES_AT_ONCE = 20

# Put the order on the queue unless it is there already. One step, so the queue and the list of who is on it always agree.
_ENQUEUE = LuaScript("""
if redis.call('ZADD', KEYS[1], 'NX', ARGV[2], ARGV[1]) == 0 then return 0 end
redis.call('XADD', KEYS[2], 'MAXLEN', '~', 100000, '*', 'order_id', ARGV[1], 'reason', ARGV[3], 'at', ARGV[2])
return 1
""")

# Take the orders that are due from one list to another, atomically: two workers never get the same one, and at no moment
# is it on neither.
_TAKE_DUE = LuaScript("""
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, ARGV[2])
for _, order in ipairs(due) do
  redis.call('ZREM', KEYS[1], order)
  redis.call('ZADD', KEYS[2], ARGV[1], order)
end
return due
""")


async def ensure_group(redis: Redis) -> None:
    try:
        await redis.xgroup_create(keys.DISPATCH_STREAM, keys.DISPATCH_GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


# ---------- the queue: orders


async def enqueue(redis: Redis, order_id: uuid.UUID | str, reason: str) -> bool:
    """False: its job is waiting already, and will see whatever has changed since."""
    return bool(await _ENQUEUE(redis, [keys.DISPATCH_QUEUED, keys.DISPATCH_STREAM], [str(order_id), f"{time.time():.3f}", reason]))


async def begin(redis: Redis, order_id: uuid.UUID | str) -> None:
    """A worker is about to look at this order. What changes from here on it may not see, so that needs a new job."""
    async with redis.pipeline(transaction=True) as pipe:
        pipe.zrem(keys.DISPATCH_QUEUED, str(order_id))
        pipe.zadd(keys.DISPATCH_WORKING, {str(order_id): time.time()})
        await pipe.execute()


async def done(redis: Redis, *order_ids: str, job: str | None = None) -> None:
    """The worker has looked at these orders, and put them on another list if somebody has to look again."""
    async with redis.pipeline(transaction=False) as pipe:
        if order_ids:
            pipe.zrem(keys.DISPATCH_WORKING, *order_ids)
        if job is not None:
            pipe.xack(keys.DISPATCH_STREAM, keys.DISPATCH_GROUP, job)
        await pipe.execute()


async def read_jobs(redis: Redis, consumer: str, count: int, block_ms: int = 1000, again: bool = False) -> list[tuple[str, dict]]:
    """The next jobs, waiting a moment for the first one. again: those this worker was given already and has not finished."""
    try:
        response = await redis.xreadgroup(
            keys.DISPATCH_GROUP, consumer, {keys.DISPATCH_STREAM: "0" if again else ">"}, count=count, block=block_ms
        )
    except ResponseError as exc:
        if "NOGROUP" in str(exc):  # the very first read, or Redis lost its data
            await ensure_group(redis)
            return []
        raise
    jobs: list[tuple[str, dict]] = []
    for _stream, messages in response or []:
        jobs.extend((message_id, fields) for message_id, fields in messages if fields)
    return jobs


async def claim_stale(redis: Redis, consumer: str, min_idle_ms: int = 60_000, count: int = 50) -> list[tuple[str, dict]]:
    """Take over jobs that another (probably dead) worker read but never acknowledged."""
    result = await redis.xautoclaim(
        keys.DISPATCH_STREAM, keys.DISPATCH_GROUP, consumer, min_idle_ms, start_id="0-0", count=count
    )
    messages = result[1] if result and len(result) > 1 else []
    return [(message_id, fields) for message_id, fields in messages if fields]


async def forget_gone_workers(redis: Redis, idle_ms: int = 3_600_000) -> None:
    """A worker that restarts comes back under a new name. The old one goes after an hour, once its jobs are taken over."""
    for worker in await redis.xinfo_consumers(keys.DISPATCH_STREAM, keys.DISPATCH_GROUP):
        if worker["idle"] > idle_ms and not worker["pending"]:
            await redis.xgroup_delconsumer(keys.DISPATCH_STREAM, keys.DISPATCH_GROUP, worker["name"])


# ---------- beside the queue: riders


async def wake_rider(redis: Redis, rider_id: uuid.UUID | str) -> None:
    """The rider can take another order: delivered one, came online, or let an offer go. Once is enough, however many
    of these happen before a worker gets to it (ZADD NX keeps the first)."""
    await redis.zadd(keys.DISPATCH_RIDERS, {str(rider_id): time.time()}, nx=True)


async def woken_riders(redis: Redis) -> list[tuple[str, float]]:
    """Riders who can take another order, and since when, the longest waiting first.

    The worker asks ten times a second. Waiting for the next one (BZPOPMIN) would take riders off the list for a worker
    that stands still and never hears of them, and unlike jobs, nobody remembers those. If the worker dies with them,
    the orders they could have had are looked at again by their next retry."""
    return await redis.zpopmin(keys.DISPATCH_RIDERS, RIDERS_AT_ONCE)


# ---------- beside the queue: orders to look at again


async def schedule(redis: Redis, order_id: uuid.UUID | str, delay_seconds: float) -> None:
    """This order went without a rider: look again later, in the slow lane (worker.retry_once). If that is already
    planned sooner, the sooner one wins (ZADD LT)."""
    await redis.zadd(keys.DISPATCH_DELAYED, {str(order_id): time.time() + delay_seconds}, lt=True)


async def due_retries(redis: Redis) -> list[str]:
    """Take the retries that are due out of the slow lane, to look at them now."""
    return list(await _TAKE_DUE(redis, [keys.DISPATCH_DELAYED, keys.DISPATCH_WORKING], [repr(time.time()), RETRIES_AT_ONCE]) or [])


# ---------- for the worker's periodic tasks, and for the monitoring


async def planned(redis: Redis, order_ids: list[str]) -> set[str]:
    """Which of these orders somebody is looking at, or going to look at."""
    if not order_ids:
        return set()
    async with redis.pipeline(transaction=True) as pipe:  # all three at the same moment: orders move between them
        for name in (keys.DISPATCH_QUEUED, keys.DISPATCH_WORKING, keys.DISPATCH_DELAYED):
            pipe.zmscore(name, order_ids)
        lists = await pipe.execute()
    return {order_id for scores in lists for order_id, score in zip(order_ids, scores, strict=True) if score is not None}


async def _group(redis: Redis) -> dict:
    try:
        groups = await redis.xinfo_groups(keys.DISPATCH_STREAM)
    except ResponseError:  # no job so far
        groups = []
    return next((g for g in groups if g.get("name") == keys.DISPATCH_GROUP), {})


async def drop_abandoned(redis: Redis) -> None:
    """Forget what workers took and died with: their orders are on no list then, and that is how they are found.

    An order may wait on the queue for as long as it takes, that alone does not mean anything. But jobs are read in their
    order: one that was queued well before the oldest job still waiting there was taken by somebody."""
    long_ago = time.time() - ABANDONED_AFTER_SECONDS
    read_until = (await _group(redis)).get("last-delivered-id", "0-0")
    still_waiting = await redis.xrange(keys.DISPATCH_STREAM, min=f"({read_until}", count=1)
    oldest = float(still_waiting[0][1]["at"]) - ABANDONED_AFTER_SECONDS if still_waiting else long_ago
    async with redis.pipeline(transaction=False) as pipe:
        pipe.zremrangebyscore(keys.DISPATCH_QUEUED, "-inf", min(oldest, long_ago))
        pipe.zremrangebyscore(keys.DISPATCH_WORKING, "-inf", long_ago)
        await pipe.execute()


async def take_turn(redis: Redis, task: str, seconds: float) -> bool:
    """True for one worker per period, so N workers do not all repeat the same periodic task."""
    return bool(await redis.set(keys.turn(task), "1", nx=True, px=int(seconds * 1000)))


async def stats(redis: Redis) -> dict:
    group = await _group(redis)
    async with redis.pipeline(transaction=False) as pipe:
        pipe.xlen(keys.DISPATCH_STREAM)
        pipe.zrange(keys.DISPATCH_QUEUED, 0, 0, withscores=True)
        for name in (keys.DISPATCH_QUEUED, keys.DISPATCH_WORKING, keys.DISPATCH_RIDERS, keys.DISPATCH_DELAYED):
            pipe.zcard(name)
        length, oldest, orders, working, riders, delayed = await pipe.execute()
    return {
        "stream_length": length,
        "pending_jobs": group.get("pending", 0),
        "lag": group.get("lag"),
        "orders_queued": orders,
        "oldest_queued_seconds": round(max(0.0, time.time() - oldest[0][1]), 2) if oldest else 0.0,
        "orders_being_searched": working,
        "riders_waiting": riders,
        "delayed_retries": delayed,
    }
