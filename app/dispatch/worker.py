"""The dispatch worker: background loops, never inside an HTTP request.

  consume     read jobs from the Redis Stream, many at once: find a rider for an order, or find an order
              for a rider who just got a free slot
  reclaim     take over jobs a dead worker read but never acknowledged
  delayed     move due retries ("no rider yet, try again in 2 s") back onto the stream
  expiry      expire offers past their 30-second deadline and re-dispatch those orders
  presence    take riders silent for 60 s offline; their open offers move on at once
  reconcile   safety net, run by one worker at a time: a READY order that somehow has no rider, no offer and
              no retry is queued again, cached order states that are lost or out of date are repaired, and orders
              nobody paid for are cancelled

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
from datetime import UTC, datetime

from redis.exceptions import RedisError
from sqlalchemy import Row, or_, select, text

from app.core import keys
from app.core.config import settings
from app.core.db import worker_session_factory
from app.core.redis import get_redis
from app.core.time import utcnow
from app.dispatch import queue
from app.dispatch.engine import DispatchResult, dispatch_order, work_for
from app.dispatch.route import ACTIVE
from app.dispatch.timing import Stopwatch, trigger_of
from app.models import Order, OrderEvent
from app.orders.service import cancel_unpaid
from app.riders.locations import sweep_offline
from app.tracking.state import (
    TERMINAL,
    load_order_states,
    publish_ops_event,
    publish_order_event,
    publish_rider_event,
    save_order_state,
)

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


async def _dispatch_and_follow_up(order_id: uuid.UUID, watch: Stopwatch | None = None) -> DispatchResult:
    redis = get_redis()
    try:
        result = await dispatch_order(order_id, watch)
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
        watch = Stopwatch(float(fields["at"]), trigger_of(fields.get("reason")))
        await _dispatch_and_follow_up(uuid.UUID(fields["order_id"]), watch)
        return
    rider_id = uuid.UUID(fields["rider_id"])
    started, queued_at = time.perf_counter(), float(fields["at"])
    job_age = max(0.0, time.time() - queued_at) * 1000
    slots, waiting = await work_for(rider_id)
    selection = (time.perf_counter() - started) * 1000
    for order_id in waiting:
        if slots <= 0:
            break
        watch = Stopwatch(queued_at, trigger_of(None, rider_job=True), rider_job={"rider_job_age": job_age, "order_selection": selection})
        result = await _dispatch_and_follow_up(order_id, watch)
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
    semaphore = asyncio.Semaphore(settings.worker_concurrency)
    running: set[asyncio.Task] = set()
    while not stop.is_set():
        try:
            jobs = await queue.read_jobs(redis, consumer, count=settings.worker_concurrency, block_ms=1000)
        except Exception as exc:
            await _trouble(stop, "could not read dispatch jobs", exc)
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
        except Exception as exc:
            await _trouble(stop, "reclaim failed", exc)


async def delayed_loop(stop: asyncio.Event) -> None:
    redis = get_redis()
    while not stop.is_set():
        try:
            await queue.move_due(redis)
        except Exception as exc:
            await _trouble(stop, "moving delayed jobs failed", exc)
        await _sleep(stop, 0.25)


async def expire_offers(condition: str, reason: str, params: dict | None = None) -> list:
    """Expire matching PENDING offers and send their orders back to dispatch. Returns the rows."""
    sql = text(EXPIRE_SQL.text.format(condition=condition))
    async with worker_session_factory()() as session:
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
        except Exception as exc:
            await _trouble(stop, "offer expiry failed", exc)
        await _sleep(stop, 0.5)


async def presence_once() -> list[str]:
    """Riders silent for 60 s: they get no more offers, the ones they have move on, and whoever is waiting for the food
    they carry is told that we lost sight of them."""
    redis = get_redis()
    swept_at = utcnow()
    gone = await sweep_offline(redis)
    if gone:
        # Only offers made before the sweep: a rider who pings again a moment later is online once more, and an offer made
        # to them since then belongs to that new session. (Before the sweep they could not have had a new one: dispatch only
        # asks riders who are in the set the sweep removes them from.)
        await expire_offers(
            "rider_id = ANY(:rider_ids) AND created_at < :swept_at",
            "rider_offline",
            {"rider_ids": [uuid.UUID(r) for r in gone], "swept_at": swept_at},
        )
    for rider_id in gone:
        await publish_ops_event(redis, {"type": "rider_offline", "rider_id": rider_id})
        carried = await load_order_states(redis, sorted(await redis.smembers(keys.rider_orders(rider_id))))
        for state in carried:
            if state and state["rider_id"] == rider_id and state["status"] in ACTIVE:
                await publish_order_event(redis, state["id"], "rider_offline", state=state)
    return gone


async def presence_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await presence_once()
        except Exception as exc:
            await _trouble(stop, "presence sweep failed", exc)
        await _sleep(stop, 2)


# Quiet for longer than its retry delay (engine.retry_delay), so an order that merely waits for its retry is left alone.
FORGOTTEN = text(
    """
    SELECT o.id FROM orders o
    WHERE o.status = 'READY' AND o.rider_id IS NULL
      AND NOT EXISTS (SELECT 1 FROM offers f WHERE f.order_id = o.id AND f.status = 'PENDING')
      AND coalesce(o.last_dispatch_at, o.ready_at) < clock_timestamp()
          - make_interval(secs => :quiet + least(extract(epoch FROM clock_timestamp() - o.ready_at) / 30, 120))
    ORDER BY o.ready_at
    LIMIT 500
    """
)


RECONCILED_AT = "reconcile:at"


async def reconcile_once() -> int:
    await cancel_unpaid()
    redis = get_redis()
    started = time.time()
    # Everything that changed since the last good run, finished orders included, however long Redis was away.
    # A minute of overlap covers changes that were being committed at the time.
    since = datetime.fromtimestamp(float(await redis.get(RECONCILED_AT) or started - 600) - 60, UTC)
    async with worker_session_factory()() as session:
        forgotten = (await session.scalars(FORGOTTEN, {"quiet": settings.dispatch_retry_max_seconds + 5})).all()
        current = (
            await session.execute(
                select(Order.id, Order.rider_id, Order.status, Order.version).where(
                    or_(Order.status.in_(("PLACED", "ACCEPTED", *ACTIVE)), Order.updated_at > since)
                )
            )
        ).all()
    for order_id in forgotten:
        await queue.enqueue(redis, order_id, "reconcile")
    if current:
        await _repair_caches(current)
    await redis.set(RECONCILED_AT, started)
    return len(forgotten)


async def _repair_caches(current: Sequence[Row]) -> None:
    """Bring Redis back in line with Postgres: order states it lost (a restart without its data) or that are older
    than the database's version (a write that never arrived), and who carries what. Whoever is watching an order
    that was out of date is told what is true now; for a finished one, that ends their stream."""
    redis = get_redis()
    cached = await load_order_states(redis, [str(row.id) for row in current])
    lost = {row.id for row, state in zip(current, cached, strict=True) if state is None and row.status not in TERMINAL}
    stale = {row.id for row, state in zip(current, cached, strict=True) if state and state["v"] < row.version}
    if lost or stale:
        async with worker_session_factory()() as session:
            orders = (await session.scalars(select(Order).where(Order.id.in_(lost | stale)))).all()
        for order in orders:
            state = await save_order_state(redis, order)
            if order.id in stale:
                await publish_order_event(redis, order.id, "status", state=state)
    async with redis.pipeline(transaction=False) as pipe:
        for row in current:
            if row.rider_id and row.status in ACTIVE:
                pipe.sadd(keys.rider_orders(row.rider_id), str(row.id))
        await pipe.execute()


async def reconcile_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        await _sleep(stop, 5)
        try:
            if await queue.take_turn(get_redis(), "reconcile", 4.5):
                await reconcile_once()
        except Exception as exc:
            await _trouble(stop, "reconcile failed", exc)


async def _trouble(stop: asyncio.Event, what: str, exc: Exception) -> None:
    """A loop never ends because something around it is away, not even at the very start: say so, wait a moment, go on."""
    away = isinstance(exc, (RedisError, OSError))  # expected during an outage: one line is enough
    log.warning("%s: %s: %s", what, type(exc).__name__, exc, exc_info=None if away else exc)
    await _sleep(stop, 1)


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def run_worker(stop: asyncio.Event) -> None:
    consumer = consumer_name()
    log.info("dispatch worker started", extra={"data": {"consumer": consumer, "t": time.time()}})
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
