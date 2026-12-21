"""The dispatch worker: background loops, never inside an HTTP request.

  consume     read jobs from the Redis Stream, many at once: find a rider for an order, or find an order
              for a rider who just got a free slot
  reclaim     take over jobs a dead worker read but never acknowledged
  delayed     move due retries ("no rider yet, try again in 2 s") back onto the stream
  expiry      expire offers past their 30-second deadline and re-dispatch those orders
  presence    take riders silent for 60 s offline; their open offers move on at once
  reconcile   safety net, run by one worker at a time: a READY order that somehow has no rider, no offer and
              no retry is queued again, and Redis caches are rebuilt if Redis lost them

Run it as its own process (python -m app.worker) or inside the API process (WORKER_MODE=embedded).
Running several copies is safe; that is how the race tests exercise it.
"""

import asyncio
import contextlib
import logging
import os
import socket
import time
import uuid
from collections.abc import Sequence

from sqlalchemy import Row, select, text

from app.core import keys
from app.core.config import settings
from app.core.db import session_factory
from app.core.redis import get_redis
from app.dispatch import queue
from app.dispatch.engine import DispatchResult, dispatch_order, work_for
from app.dispatch.route import ACTIVE
from app.models import Order, OrderEvent
from app.riders.locations import sweep_offline
from app.tracking.state import publish_ops_event, publish_rider_event, save_order_state

log = logging.getLogger("tomato.worker")

EXPIRE_SQL = text(
    """
    UPDATE offers SET status = 'EXPIRED', responded_at = clock_timestamp(), close_reason = :reason
    WHERE id IN (
        SELECT id FROM offers
        WHERE status = 'PENDING' AND {condition}
        ORDER BY expires_at
        LIMIT 500
        FOR UPDATE SKIP LOCKED
    )
    RETURNING id, order_id, rider_id
    """
)


def consumer_name() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


async def _dispatch_and_follow_up(order_id: uuid.UUID) -> DispatchResult:
    redis = get_redis()
    try:
        result = await dispatch_order(order_id)
    except Exception:
        log.exception("dispatch failed for %s; retrying shortly", order_id)
        result = DispatchResult("failed", retry_in=settings.dispatch_retry_seconds)
    if result.retry_in == 0:
        await queue.enqueue(redis, order_id, result.outcome)
    elif result.retry_in is not None:
        await queue.schedule(redis, order_id, result.retry_in)
    return result


async def run_job(fields: dict) -> None:
    if "order_id" in fields:
        await _dispatch_and_follow_up(uuid.UUID(fields["order_id"]))
        return
    rider_id = uuid.UUID(fields["rider_id"])
    slots, waiting = await work_for(rider_id)
    for order_id in waiting:
        if slots <= 0:
            break
        result = await _dispatch_and_follow_up(order_id)
        slots -= result.rider_id == rider_id


async def _handle_job(message_id: str, fields: dict, semaphore: asyncio.Semaphore) -> None:
    redis = get_redis()
    try:
        await run_job(fields)
    except Exception:  # Redis or Postgres is away, or the job is malformed: the reconcile loop covers the order
        log.warning("dispatch job failed: %s", fields, exc_info=True)
    finally:
        with contextlib.suppress(Exception):
            await queue.ack(redis, message_id)
        semaphore.release()


async def consume_loop(stop: asyncio.Event, consumer: str) -> None:
    redis = get_redis()
    await queue.ensure_group(redis)
    semaphore = asyncio.Semaphore(settings.worker_concurrency)
    running: set[asyncio.Task] = set()
    while not stop.is_set():
        try:
            jobs = await queue.read_jobs(redis, consumer, count=settings.worker_concurrency, block_ms=1000)
        except Exception:
            log.warning("could not read dispatch jobs", exc_info=True)
            await asyncio.sleep(1)
            continue
        for message_id, fields in jobs:
            await semaphore.acquire()
            task = asyncio.create_task(_handle_job(message_id, fields, semaphore))
            running.add(task)
            task.add_done_callback(running.discard)
    if running:
        await asyncio.gather(*running, return_exceptions=True)


async def reclaim_loop(stop: asyncio.Event, consumer: str) -> None:
    redis = get_redis()
    while not stop.is_set():
        await _sleep(stop, 15)
        try:
            for message_id, fields in await queue.claim_stale(redis, consumer):
                if "rider_id" in fields:
                    await queue.wake_rider(redis, fields["rider_id"], "reclaimed")
                elif "order_id" in fields:
                    await queue.enqueue(redis, fields["order_id"], "reclaimed")
                await queue.ack(redis, message_id)
        except Exception:
            log.warning("reclaim failed", exc_info=True)


async def delayed_loop(stop: asyncio.Event) -> None:
    redis = get_redis()
    while not stop.is_set():
        try:
            await queue.move_due(redis)
        except Exception:
            log.warning("moving delayed jobs failed", exc_info=True)
        await _sleep(stop, 0.25)


async def expire_offers(condition: str, reason: str, params: dict | None = None) -> list:
    """Expire matching PENDING offers and send their orders back to dispatch. Returns the rows."""
    sql = text(EXPIRE_SQL.text.format(condition=condition))
    async with session_factory()() as session:
        async with session.begin():
            rows = (await session.execute(sql, {"reason": reason, **(params or {})})).all()
            for row in rows:
                session.add(
                    OrderEvent(
                        order_id=row.order_id,
                        type="offer_expired",
                        data={"offer_id": str(row.id), "rider_id": str(row.rider_id), "reason": reason},
                    )
                )
    redis = get_redis()
    for row in rows:
        await queue.enqueue(redis, row.order_id, "offer_expired")
        if reason != "rider_offline":
            await queue.wake_rider(redis, row.rider_id, "offer_expired")
        with contextlib.suppress(Exception):
            await publish_rider_event(
                redis, row.rider_id, {"type": "offer_expired", "offer_id": str(row.id), "order_id": str(row.order_id)}
            )
    return rows


async def expiry_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await expire_offers("expires_at <= clock_timestamp()", "timeout")
        except Exception:
            log.warning("offer expiry failed", exc_info=True)
        await _sleep(stop, 0.5)


async def presence_loop(stop: asyncio.Event) -> None:
    redis = get_redis()
    while not stop.is_set():
        try:
            gone = await sweep_offline(redis)
            if gone:
                ids = [uuid.UUID(r) for r in gone]
                await expire_offers("rider_id = ANY(:rider_ids)", "rider_offline", {"rider_ids": ids})
                for rider_id in gone:
                    await publish_ops_event(redis, {"type": "rider_offline", "rider_id": rider_id})
        except Exception:
            log.warning("presence sweep failed", exc_info=True)
        await _sleep(stop, 2)


# Longer than the longest retry delay, so an order that is merely waiting for its retry is left alone.
FORGOTTEN = text(
    """
    SELECT o.id FROM orders o
    WHERE o.status = 'READY' AND o.rider_id IS NULL
      AND NOT EXISTS (SELECT 1 FROM offers f WHERE f.order_id = o.id AND f.status = 'PENDING')
      AND coalesce(o.last_dispatch_at, o.ready_at) < clock_timestamp() - make_interval(secs => :quiet)
    ORDER BY o.ready_at
    LIMIT 500
    """
)


async def reconcile_once() -> int:
    redis = get_redis()
    async with session_factory()() as session:
        forgotten = (await session.scalars(FORGOTTEN, {"quiet": settings.dispatch_retry_max_seconds + 5})).all()
        active = (
            await session.execute(
                select(Order.id, Order.rider_id, Order.status).where(Order.status.in_(("PLACED", "ACCEPTED", *ACTIVE)))
            )
        ).all()
    for order_id in forgotten:
        await queue.enqueue(redis, order_id, "reconcile")
    if active:
        await _rebuild_caches(active)
    return len(forgotten)


async def _rebuild_caches(active: Sequence[Row]) -> None:
    """What Redis may have lost (a restart without its data): cached order states, and who carries what."""
    redis = get_redis()
    cached = await redis.mget([keys.order_track(row.id) for row in active])
    lost = [row.id for row, state in zip(active, cached, strict=True) if state is None]
    if lost:
        async with session_factory()() as session:
            orders = (await session.scalars(select(Order).where(Order.id.in_(lost)))).all()
        for order in orders:
            await save_order_state(redis, order)
    async with redis.pipeline(transaction=False) as pipe:
        for row in active:
            if row.rider_id and row.status in ACTIVE:
                pipe.sadd(keys.rider_orders(row.rider_id), str(row.id))
        await pipe.execute()


async def reconcile_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        await _sleep(stop, 5)
        try:
            if await queue.take_turn(get_redis(), "reconcile", 4.5):
                await reconcile_once()
        except Exception:
            log.warning("reconcile failed", exc_info=True)


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def run_worker(stop: asyncio.Event) -> None:
    consumer = consumer_name()
    log.info("dispatch worker started", extra={"data": {"consumer": consumer, "t": time.time()}})
    await queue.ensure_group(get_redis())
    loops = [
        consume_loop(stop, consumer),
        reclaim_loop(stop, consumer),
        delayed_loop(stop),
        expiry_loop(stop),
        presence_loop(stop),
        reconcile_loop(stop),
    ]
    await asyncio.gather(*loops)
    log.info("dispatch worker stopped")
