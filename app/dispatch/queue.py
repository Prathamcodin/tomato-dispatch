"""The dispatch queue: a Redis Stream read by a consumer group, plus a sorted set of delayed retries.

Two kinds of job: "find a rider for this order" and "this rider has a free slot, find them an order".
The second kind is why a waiting order is served the moment somebody frees up, not at its next retry.

- Each job is delivered to one worker of the group at a time and acknowledged after it is handled.
- If a worker dies mid-job, the job stays "pending" in the group; another worker claims it after
  60 s (XAUTOCLAIM), so no job is lost.
- Delivering a job twice is harmless: dispatching is idempotent (the order row lock and the
  one-pending-offer-per-order index make a second run a no-op).
"""

import time
import uuid

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from app.core import keys
from app.core.redis import LuaScript

# Pop every delayed job that is due, atomically (so two workers never move the same one).
_POP_DUE = LuaScript("""
local due = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', ARGV[1], 'LIMIT', 0, ARGV[2])
if #due > 0 then redis.call('ZREM', KEYS[1], unpack(due)) end
return due
""")


async def ensure_group(redis: Redis) -> None:
    try:
        await redis.xgroup_create(keys.DISPATCH_STREAM, keys.DISPATCH_GROUP, id="0", mkstream=True)
    except ResponseError as exc:
        if "BUSYGROUP" not in str(exc):
            raise


async def enqueue(redis: Redis, order_id: uuid.UUID | str, reason: str) -> None:
    await redis.xadd(
        keys.DISPATCH_STREAM,
        {"order_id": str(order_id), "reason": reason, "at": f"{time.time():.3f}"},
        maxlen=100_000,
        approximate=True,
    )


async def wake_rider(redis: Redis, rider_id: uuid.UUID | str, reason: str) -> None:
    """The rider can take another order: delivered one, came online, or let an offer go."""
    await redis.xadd(
        keys.DISPATCH_STREAM,
        {"rider_id": str(rider_id), "reason": reason, "at": f"{time.time():.3f}"},
        maxlen=100_000,
        approximate=True,
    )


async def schedule(redis: Redis, order_id: uuid.UUID | str, delay_seconds: float) -> None:
    """Retry later. If a retry is already scheduled sooner, the sooner one wins (ZADD LT)."""
    await redis.zadd(keys.DISPATCH_DELAYED, {str(order_id): time.time() + delay_seconds}, lt=True)


async def move_due(redis: Redis, limit: int = 200) -> int:
    due = await _POP_DUE(redis, [keys.DISPATCH_DELAYED], [repr(time.time()), limit])
    for order_id in due or []:
        await enqueue(redis, order_id, "retry")
    return len(due or [])


async def read_jobs(redis: Redis, consumer: str, count: int, block_ms: int = 1000) -> list[tuple[str, dict]]:
    try:
        response = await redis.xreadgroup(
            keys.DISPATCH_GROUP, consumer, {keys.DISPATCH_STREAM: ">"}, count=count, block=block_ms
        )
    except ResponseError as exc:
        if "NOGROUP" in str(exc):  # the very first read, or Redis lost its data
            await ensure_group(redis)
            return []
        raise
    jobs: list[tuple[str, dict]] = []
    for _stream, messages in response or []:
        jobs.extend((message_id, fields) for message_id, fields in messages)
    return jobs


async def claim_stale(redis: Redis, consumer: str, min_idle_ms: int = 60_000, count: int = 50) -> list[tuple[str, dict]]:
    """Take over jobs that another (probably dead) worker read but never acknowledged."""
    result = await redis.xautoclaim(
        keys.DISPATCH_STREAM, keys.DISPATCH_GROUP, consumer, min_idle_ms, start_id="0-0", count=count
    )
    messages = result[1] if result and len(result) > 1 else []
    return [(message_id, fields) for message_id, fields in messages if fields]


async def take_turn(redis: Redis, task: str, seconds: float) -> bool:
    """True for one worker per period, so N workers do not all repeat the same periodic task."""
    return bool(await redis.set(keys.turn(task), "1", nx=True, px=int(seconds * 1000)))


async def ack(redis: Redis, message_id: str) -> None:
    await redis.xack(keys.DISPATCH_STREAM, keys.DISPATCH_GROUP, message_id)


async def stats(redis: Redis) -> dict:
    try:
        groups = await redis.xinfo_groups(keys.DISPATCH_STREAM)
    except ResponseError:
        groups = []
    group = next((g for g in groups if g.get("name") == keys.DISPATCH_GROUP), {})
    return {
        "stream_length": await redis.xlen(keys.DISPATCH_STREAM),
        "pending_jobs": group.get("pending", 0),
        "lag": group.get("lag"),
        "delayed_retries": await redis.zcard(keys.DISPATCH_DELAYED),
    }
