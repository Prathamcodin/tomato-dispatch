"""The dispatch worker: background loops, never inside an HTTP request.

  consume     read dispatch jobs from the Redis Stream and dispatch each order (many at once)
  reclaim     take over jobs a dead worker read but never acknowledged
  delayed     move due retries ("no rider yet, try again in 2 s") back onto the stream
  expiry      expire offers past their 30-second deadline and re-dispatch those orders
  presence    take riders silent for 60 s offline; their open offers move on at once
  reconcile   safety net: any READY order with no rider and no open offer is queued again,
              and Redis caches are rebuilt if Redis lost them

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

from sqlalchemy import func, select, text, update

from app.core import keys
from app.core.config import settings
from app.core.db import session_factory
from app.core.redis import get_redis
from app.dispatch import queue
from app.dispatch.engine import dispatch_order
from app.models import Offer, Order, OrderEvent, Rider
from app.riders.locations import sweep_offline
from app.tracking.state import publish_ops_event, publish_order_event, publish_rider_event, save_order_state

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


async def _handle_job(message_id: str, fields: dict, semaphore: asyncio.Semaphore) -> None:
    redis = get_redis()
    try:
        order_id = uuid.UUID(fields.get("order_id", ""))
    except ValueError:
        await queue.ack(redis, message_id)
        semaphore.release()
        return
    try:
        result = await dispatch_order(order_id)
        if result.retry_in:
            await queue.schedule(redis, order_id, result.retry_in)
    except Exception:
        log.exception("dispatch failed for %s; retrying shortly", order_id)
        with contextlib.suppress(Exception):
            await queue.schedule(redis, order_id, settings.dispatch_retry_seconds)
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
                order_id = fields.get("order_id")
                if order_id:
                    await queue.enqueue(redis, order_id, "reclaimed")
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


async def reconcile_once() -> int:
    redis = get_redis()
    async with session_factory()() as session:
        stuck = (
            await session.scalars(
                text(
                    """
                    SELECT o.id FROM orders o
                    WHERE o.status = 'READY' AND o.rider_id IS NULL
                      AND NOT EXISTS (SELECT 1 FROM offers f WHERE f.order_id = o.id AND f.status = 'PENDING')
                      AND (o.last_dispatch_at IS NULL OR o.last_dispatch_at < clock_timestamp() - interval '8 seconds')
                    ORDER BY o.ready_at
                    LIMIT 500
                    """
                )
            )
        ).all()
        active = (
            await session.scalars(select(Order).where(Order.status.in_(("PLACED", "ACCEPTED", "READY", "PICKED_UP"))))
        ).all()
    for order_id in stuck:
        await queue.enqueue(redis, order_id, "reconcile")
    # Rebuild Redis caches if they were lost (e.g. Redis restarted without persistence).
    if active:
        exists = await redis.mget([keys.order_track(o.id) for o in active])
        for order, cached in zip(active, exists, strict=True):
            if cached is None:
                await save_order_state(redis, order)
            if order.rider_id and order.status in ("READY", "PICKED_UP"):
                await redis.sadd(keys.rider_orders(order.rider_id), str(order.id))
    return len(stuck)


async def reassign_lost_riders(now: float | None = None) -> list[uuid.UUID]:
    """Take a READY order back from a rider who accepted it and then went silent before pickup.

    Off unless RIDER_REASSIGN_AFTER_SECONDS is set: by default an accepted order stays with its rider."""
    if settings.rider_reassign_after_seconds <= 0:
        return []
    redis = get_redis()
    now = now or time.time()
    async with session_factory()() as session:
        assigned = (
            await session.execute(select(Order.id, Order.rider_id).where(Order.status == "READY", Order.rider_id.is_not(None)))
        ).all()
    if not assigned:
        return []
    async with redis.pipeline(transaction=False) as pipe:
        for _, rider_id in assigned:
            pipe.hget(keys.rider_location(rider_id), "ts")
        last_pings = await pipe.execute()
    lost = [
        (order_id, rider_id)
        for (order_id, rider_id), ts in zip(assigned, last_pings, strict=True)
        if ts is None or now - float(ts) > settings.rider_reassign_after_seconds
    ]
    reassigned: list[uuid.UUID] = []
    for order_id, rider_id in lost:
        async with session_factory()() as session:
            async with session.begin():
                order = (
                    await session.execute(
                        select(Order).where(Order.id == order_id).with_for_update(key_share=True).execution_options(populate_existing=True)
                    )
                ).scalar_one_or_none()
                if order is None or order.status != "READY" or order.rider_id != rider_id:
                    continue  # it moved on meanwhile (picked up, cancelled, ...)
                order.rider_id = None
                order.assigned_at = None
                order.version += 1
                await session.execute(
                    update(Rider).where(Rider.id == rider_id, Rider.active_orders > 0).values(active_orders=Rider.active_orders - 1)
                )
                await session.execute(
                    update(Offer)
                    .where(Offer.order_id == order_id, Offer.status == "ACCEPTED")
                    .values(status="CANCELLED", close_reason="rider_lost_reassigned", responded_at=func.clock_timestamp())
                )
                session.add(
                    OrderEvent(
                        order_id=order_id,
                        type="rider_reassigned",
                        data={"rider_id": str(rider_id), "reason": "no location update before pickup"},
                    )
                )
        await redis.srem(keys.rider_orders(rider_id), str(order_id))
        await save_order_state(redis, order)
        await publish_order_event(redis, order_id, "status", extra={"dispatch": "rider_changed"})
        await publish_rider_event(redis, rider_id, {"type": "order_reassigned", "order_id": str(order_id)})
        await queue.enqueue(redis, order_id, "rider_lost")
        reassigned.append(order_id)
    return reassigned


async def reconcile_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        await _sleep(stop, 5)
        try:
            await reconcile_once()
            await reassign_lost_riders()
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
