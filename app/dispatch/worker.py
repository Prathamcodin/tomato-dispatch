"""The dispatch worker: background loops, never inside an HTTP request.

  consume     read jobs from the Redis Stream, several at once: find a rider for an order
  riders      beside the queue: find an order for riders who just got a free slot, if any order is left waiting
  retry       beside the queue: look again for the orders that went without a rider
  expiry      expire offers past their 30-second deadline and re-dispatch those orders
  presence    take riders silent for 60 s offline; their open offers move on at once
  recover     safety net 1, every second, one worker at a time: a READY order that nobody has and nobody is going to
              look at was lost on the way (Redis was away, a worker died), and is queued again
  reconcile   safety net 2, every five seconds, one worker at a time: cached order states that are lost or out of date
              are repaired, orders nobody pays for or can deliver are given up, and once an hour what nobody needs any
              more is deleted
  reclaim     take over jobs a dead worker read but never acknowledged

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
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime

from redis.exceptions import RedisError
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import Row, or_, select, text

from app.auth import sessions
from app.core import keys
from app.core.config import settings
from app.core.db import worker_read_session_factory, worker_session_factory
from app.core.redis import get_redis
from app.core.time import utcnow
from app.dispatch import queue, timing
from app.dispatch.engine import DispatchResult, Nobody, anybody_left_waiting, dispatch_order, glance, work_for
from app.dispatch.route import ACTIVE
from app.dispatch.timing import Stopwatch, trigger_of
from app.models import Order, OrderEvent
from app.orders.service import cancel_left_tests, cancel_undeliverable, cancel_unpaid
from app.orders.state_machine import TERMINAL
from app.riders.locations import RIDER_ORDERS_KEPT_SECONDS, sweep_offline
from app.tracking.state import load_order_states, publish_order_event, publish_rider_event, save_order_state

log = logging.getLogger("tomato.worker")

SECOND_LOOK_SECONDS = 0.5
LOST_AFTER_SECONDS = 2.0  # an order nobody has looked at: normally that takes milliseconds
SURE_AFTER_SECONDS = 0.5  # an offer is closed, and milliseconds later its order is on the queue again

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


async def dispatch_and_follow_up(order_id: uuid.UUID, watch: Stopwatch | None = None) -> DispatchResult:
    redis = get_redis()
    try:
        result = await dispatch_order(order_id, watch)
    except Exception:  # most likely a connection that died, so the first time we try again soon
        log.exception("dispatch failed for %s; retrying shortly", order_id)
        again = watch is not None and watch.trigger == "retry"
        result = DispatchResult("failed", retry_in=settings.dispatch_retry_seconds if again else SECOND_LOOK_SECONDS)
    if result.retry_in is not None:
        # A rider may have become free during the order's first search. We did not see them, and they did not see this
        # order: it only counts as left waiting now. So the second look comes soon (then see engine.retry_delay).
        first = result.outcome == "no_rider" and result.attempt == 1
        await queue.schedule(redis, order_id, SECOND_LOOK_SECONDS if first else result.retry_in)
    return result


async def retry_once() -> int:
    """The slow lane: orders that went without a rider, one at a time and beside the queue, so that however many there are,
    a new order never waits behind them. Most of them cost one quick glance and are put back."""
    redis = get_redis()
    due = await queue.due_retries(redis)
    nobody_at: Nobody = set()
    for order_id in due:
        try:
            look = await glance(order_id, nobody_at)
            if look.somebody:
                await dispatch_and_follow_up(uuid.UUID(order_id), Stopwatch(time.time(), "retry"))
            elif look.waiting:
                await queue.schedule(redis, order_id, look.retry_in)
        except (RedisError, OSError):
            raise
        except Exception:
            log.exception("retry failed for %s", order_id)
            await queue.schedule(redis, order_id, settings.dispatch_retry_max_seconds)
    if due:
        await queue.done(redis, *due)
        await timing.count(redis, glances=len(due))
    return len(due)


async def run_job(fields: dict) -> None:
    """Find a rider for one order."""
    redis, order_id = get_redis(), fields["order_id"]
    watch = Stopwatch(float(fields["at"]), trigger_of(fields.get("reason")))
    # Before anything about the order is read: whatever changes from now on must be able to queue it again.
    await queue.begin(redis, order_id)
    await dispatch_and_follow_up(uuid.UUID(order_id), watch)
    await queue.done(redis, order_id)


async def _handle_job(message_id: str, fields: dict) -> None:
    try:
        await run_job(fields)
    except Exception:  # Redis or Postgres is away, or the job is malformed: the recover loop covers the order
        log.warning("dispatch job failed: %s", fields, exc_info=True)
    with contextlib.suppress(Exception):
        await queue.done(get_redis(), job=message_id)


async def consume_loop(stop: asyncio.Event, consumer: str) -> None:
    """Takes only as many jobs as it can start at once. The rest stays on the queue, for whichever worker is free first.

    When a read breaks off, there may have been jobs in the answer that never arrived, and nobody else will get them. So
    the next question is what we were given already."""
    redis = get_redis()
    running: dict[str, asyncio.Task] = {}
    broke_off = False
    while not stop.is_set():
        free = settings.worker_concurrency - len(running)
        if free <= 0:
            await asyncio.wait(running.values(), return_when=asyncio.FIRST_COMPLETED)
            continue
        try:
            jobs = await queue.read_jobs(redis, consumer, count=100 if broke_off else free, again=broke_off)
            broke_off = False
        except Exception as exc:
            broke_off = True
            await _trouble(stop, "could not read dispatch jobs", exc)
            continue
        for message_id, fields in jobs:
            if message_id not in running:
                running[message_id] = asyncio.create_task(_handle_job(message_id, fields))
                running[message_id].add_done_callback(lambda _task, job=message_id: running.pop(job))
    if running:
        await asyncio.gather(*running.values(), return_exceptions=True)


async def find_work(rider_id: uuid.UUID, free_since: float) -> None:
    """Find orders for a rider who can take one or more."""
    began, job_age = time.perf_counter(), max(0.0, time.time() - free_since) * 1000
    slots, waiting = await work_for(rider_id)
    selection = (time.perf_counter() - began) * 1000
    for order_id in waiting:
        if slots <= 0:
            break
        watch = Stopwatch(free_since, trigger_of(None, rider_job=True), rider_job={"rider_job_age": job_age, "order_selection": selection})
        result = await dispatch_and_follow_up(order_id, watch)
        slots -= result.rider_id == rider_id


async def serve_riders_once() -> int:
    """Riders who can take another order, beside the queue and many at a time, so that a crowd coming online together
    holds nobody up. One question answers for all of them, nearly always with no: is any order left waiting?"""
    redis = get_redis()
    riders = await queue.woken_riders(redis)
    if not riders:
        return 0
    if await anybody_left_waiting():
        for rider_id, free_since in riders:
            try:
                await find_work(uuid.UUID(rider_id), free_since)
            except (RedisError, OSError):
                raise
            except Exception:
                log.exception("finding work for rider %s failed", rider_id)
    await timing.count(redis, riders_woken=len(riders))
    return len(riders)


async def beside_the_queue(stop: asyncio.Event, what: str, once: Callable[[], Awaitable[int]]) -> None:
    """Again at once as long as there is something to do, and ten times a second when there is not."""
    while not stop.is_set():
        try:
            if not await once():
                await _sleep(stop, 0.1)
        except Exception as exc:
            await _trouble(stop, f"{what} failed", exc)


async def reclaim_loop(stop: asyncio.Event, consumer: str) -> None:
    redis = get_redis()
    while not stop.is_set():
        await _sleep(stop, 15)
        try:
            for message_id, fields in await queue.claim_stale(redis, consumer):
                if "order_id" in fields:
                    await queue.enqueue(redis, fields["order_id"], "reclaimed")
                await queue.done(redis, job=message_id)
            await queue.forget_gone_workers(redis)
        except Exception as exc:
            await _trouble(stop, "reclaim failed", exc)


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
            await queue.wake_rider(redis, row.rider_id)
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
            "rider_id = ANY ((SELECT CAST(:rider_ids AS text[])::uuid[])::uuid[]) AND created_at < :swept_at",  # see core.db.any_of
            "rider_offline",
            {"rider_ids": gone, "swept_at": swept_at},
        )
    for rider_id in gone:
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


# READY orders that nobody has or is being asked about, and that nobody has searched for lately: never, 2 s after they
# became READY; or not for longer than any retry delay (engine.retry_delay).
OVERDUE = text(
    """
    SELECT o.id::text AS id, o.dispatch_attempts > 0 AS searched FROM orders o
    WHERE o.status = 'READY' AND o.rider_id IS NULL
      AND NOT EXISTS (SELECT 1 FROM offers f WHERE f.order_id = o.id AND f.status = 'PENDING')
      AND CASE WHEN o.dispatch_attempts = 0 THEN o.ready_at < clock_timestamp() - make_interval(secs => :unsearched)
          ELSE coalesce(o.last_dispatch_at, o.ready_at) < clock_timestamp()
               - make_interval(secs => :quiet + least(extract(epoch FROM clock_timestamp() - o.ready_at) / 30, 120)) END
    ORDER BY o.ready_at
    LIMIT 5000
    """
)


async def _overdue() -> dict[str, bool]:
    """order -> has anybody ever searched for it?"""
    async with worker_read_session_factory()() as session:
        found = await session.execute(OVERDUE, {"unsearched": LOST_AFTER_SECONDS, "quiet": settings.dispatch_retry_max_seconds + 5})
        return {row.id: row.searched for row in found}


async def recover_once() -> int:
    """Queue the orders again that got lost: READY was saved in Postgres, but Redis was away when the job should have gone
    onto the queue, or lost its data, or the worker who had the job died. So the READY row itself is the record that
    cannot get lost, and the queue is only the quick way to a worker.

    Overdue is not lost: in a long queue each order still has its job, and when riders are short its retry. Those are
    left alone. Queueing them again would make a busy evening worse."""
    redis = get_redis()
    await queue.drop_abandoned(redis)
    overdue = await _overdue()
    missing = overdue.keys() - await queue.planned(redis, list(overdue))
    if missing:
        # Not lost yet: a search may have ended between the two questions, or an offer was just closed and the order is about
        # to be queued. So both are asked again a moment later, the other way round. Who is left was lost.
        await asyncio.sleep(SURE_AFTER_SECONDS)
        missing -= await queue.planned(redis, list(missing))
        missing &= (await _overdue()).keys()
    lost = {order_id: searched for order_id, searched in overdue.items() if order_id in missing}
    for order_id, searched in lost.items():
        if searched:  # it is a retry, so it must not stand in front of new orders
            await queue.schedule(redis, order_id, 0)
        else:
            await queue.enqueue(redis, order_id, "reconcile")
    if lost:
        log.warning("orders without a job: queued again", extra={"data": {"count": len(lost), "first": next(iter(lost))}})
        await timing.count(redis, lost_orders_found=len(lost))
    return len(lost)


async def recover_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        await _sleep(stop, 1)
        try:
            if await queue.take_turn(get_redis(), "recover", 0.9):
                await recover_once()
        except Exception as exc:
            await _trouble(stop, "looking for lost orders failed", exc)


RECONCILED_AT = "reconcile:at"


async def reconcile_once() -> int:
    """Bring everything back in line with Postgres. Returns how many orders had lost their job."""
    await cancel_unpaid()
    await cancel_undeliverable()
    await cancel_left_tests()
    lost = await recover_once()
    redis = get_redis()
    started = time.time()
    # Everything that changed since the last good run, finished orders included, however long Redis was away.
    # A minute of overlap covers changes that were being committed at the time.
    since = datetime.fromtimestamp(float(await redis.get(RECONCILED_AT) or started - 600) - 60, UTC)
    async with worker_session_factory()() as session:
        current = (
            await session.execute(
                select(Order.id, Order.rider_id, Order.status, Order.version).where(
                    or_(Order.status.in_(("PLACED", "ACCEPTED", *ACTIVE)), Order.updated_at > since)
                )
            )
        ).all()
    if current:
        await _repair_caches(current)
    await redis.set(RECONCILED_AT, started)
    return lost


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
                pipe.expire(keys.rider_orders(row.rider_id), RIDER_ORDERS_KEPT_SECONDS)
            elif row.rider_id:  # finished for good, so nobody can be adding it at this moment
                pipe.srem(keys.rider_orders(row.rider_id), str(row.id))
        await pipe.execute()


async def reconcile_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        await _sleep(stop, 5)
        try:
            if await queue.take_turn(get_redis(), "reconcile", 4.5):
                await reconcile_once()
            if await queue.take_turn(get_redis(), "housekeeping", 3600):
                async with worker_session_factory()() as session:
                    await sessions.forget_old(session)
        except Exception as exc:
            await _trouble(stop, "reconcile failed", exc)


async def _trouble(stop: asyncio.Event, what: str, exc: Exception) -> None:
    """A loop never ends because something around it is away, not even at the very start: say so, wait a moment, go on."""
    away = isinstance(exc, (RedisError, OSError))  # expected during an outage: one line is enough
    log.warning("%s: %s: %s", what, type(exc).__name__, exc, exc_info=None if away else exc)
    # Whoever ran into a timeout has waited for seconds already. Most of all after this process stood still for a while (a
    # paused container, a sleeping machine): its connections are dead then, and everything on the queue is late as it is.
    if not isinstance(exc, (RedisTimeoutError, TimeoutError)):
        await _sleep(stop, 1)


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


async def run_worker(stop: asyncio.Event) -> None:
    consumer = consumer_name()
    log.info("dispatch worker started", extra={"data": {"consumer": consumer, "t": time.time()}})
    loops = [
        consume_loop(stop, consumer),
        beside_the_queue(stop, "finding work for free riders", serve_riders_once),
        beside_the_queue(stop, "retrying waiting orders", retry_once),
        expiry_loop(stop),
        presence_loop(stop),
        recover_loop(stop),
        reconcile_loop(stop),
        reclaim_loop(stop, consumer),
    ]
    await asyncio.gather(*loops)
    log.info("dispatch worker stopped")
