"""Dispatching one READY order: pick the best rider and give them a 30-second offer.

Why this is safe with many workers running at once:
1. The order row is locked (SELECT ... FOR NO KEY UPDATE SKIP LOCKED). Two workers can never
   dispatch the same order at the same moment; the second simply skips it.
2. A partial unique index allows only one PENDING offer per order, enforced by Postgres.
3. Before offering, the chosen rider's row is locked and their load is re-checked:
   active orders + open offers must stay below capacity, so a rider is never offered more
   than they can carry.
Why it does not deadlock: locks are taken order first, then rider, and never more than one rider
at a time. NO KEY UPDATE locks still exclude each other, but let other transactions insert rows
that merely refer to the order (its event history), so an accept and the expiry sweeper working
on the same offer cannot block each other in a circle.
The rider's accept (app/riders/offers.py) does the final, atomic assignment.
"""

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import and_, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import session_factory
from app.core.geo import haversine_km
from app.core.redis import get_redis
from app.core.time import iso, utcnow
from app.dispatch import scoring
from app.models import Offer, Order, OrderEvent, Rider
from app.riders.locations import nearby_online_riders
from app.tracking.state import publish_order_event, publish_rider_event

log = logging.getLogger("tomato.dispatch")


@dataclass
class DispatchResult:
    outcome: str  # offered | no_rider | not_needed | already_offered | locked | missing
    offer_id: uuid.UUID | None = None
    rider_id: uuid.UUID | None = None
    retry_in: float | None = None
    surge: dict | None = None


def _order_view(order: Order) -> dict:
    return {
        "id": str(order.id),
        "status": order.status,
        "pickup_lat": order.pickup_lat,
        "pickup_lng": order.pickup_lng,
        "dropoff_lat": order.dropoff_lat,
        "dropoff_lng": order.dropoff_lng,
    }


async def _waiting_demand(session: AsyncSession, order: Order) -> int:
    rows = await session.execute(
        select(Order.pickup_lat, Order.pickup_lng).where(Order.status == "READY", Order.rider_id.is_(None))
    )
    return sum(
        1
        for lat, lng in rows
        if haversine_km(order.pickup_lat, order.pickup_lng, lat, lng) <= scoring.SURGE_AREA_KM
    )


async def choose_rider(session: AsyncSession, order: Order) -> tuple[scoring.Candidate | None, scoring.Surge]:
    redis = get_redis()
    radius = settings.dispatch_radius_km
    nearby = await nearby_online_riders(redis, order.pickup_lat, order.pickup_lng, radius * 1.5)
    if not nearby:
        return None, scoring.surge_level(await _waiting_demand(session, order), 0)

    rider_ids = [uuid.UUID(rid) for rid, _ in nearby]
    pending_counts = dict(
        (
            await session.execute(
                select(Offer.rider_id, func.count())
                .where(Offer.rider_id.in_(rider_ids), Offer.status == "PENDING")
                .group_by(Offer.rider_id)
            )
        ).all()
    )
    riders = {
        r.id: r
        for r in (await session.execute(select(Rider).where(Rider.id.in_(rider_ids)))).scalars()
    }
    recently_offered = set(
        (
            await session.scalars(
                select(Offer.rider_id).where(
                    Offer.order_id == order.id,
                    Offer.created_at > utcnow() - timedelta(seconds=settings.rider_reoffer_cooldown_seconds),
                )
            )
        ).all()
    )
    carried: dict[uuid.UUID, list[dict]] = {}
    busy_ids = [rid for rid in rider_ids if rid in riders and riders[rid].active_orders > 0]
    if busy_ids:
        rows = await session.execute(
            select(Order).where(Order.rider_id.in_(busy_ids), Order.status.in_(("READY", "PICKED_UP")))
        )
        for other in rows.scalars():
            carried.setdefault(other.rider_id, []).append(_order_view(other))

    supply = sum(
        1
        for rid, dist in nearby
        if dist <= scoring.SURGE_AREA_KM
        and (r := riders.get(uuid.UUID(rid))) is not None
        and r.active_orders + pending_counts.get(r.id, 0) < r.capacity
    )
    surge = scoring.surge_level(await _waiting_demand(session, order), supply)
    max_radius = radius * (1.5 if surge.level == "surge" else 1.0)
    view = _order_view(order)

    candidates: list[scoring.Candidate] = []
    for rid_str, distance in nearby:
        rid = uuid.UUID(rid_str)
        rider = riders.get(rid)
        if rider is None or rid in recently_offered or distance > max_radius:
            continue
        pending = pending_counts.get(rid, 0)
        if rider.active_orders + pending >= rider.capacity:
            continue
        candidates.append(scoring.score_candidate(rid_str, distance, carried.get(rid, []), pending, view, surge))

    for candidate in sorted(candidates, key=lambda c: c.score):
        # Lock the rider and re-check their load now that nobody else can change it. The savepoint lets
        # us give the lock back if they turn out to be full: holding one rider while waiting for the
        # next is how competing dispatchers would deadlock.
        rider_id = uuid.UUID(candidate.rider_id)
        savepoint = await session.begin_nested()
        load = (
            await session.execute(
                select(Rider.active_orders, Rider.capacity).where(Rider.id == rider_id).with_for_update(key_share=True)
            )
        ).one()
        open_offers = await session.scalar(
            select(func.count()).select_from(Offer).where(Offer.rider_id == rider_id, Offer.status == "PENDING")
        )
        if load.active_orders + (open_offers or 0) < load.capacity:
            await savepoint.commit()  # the lock stays until the offer is saved
            return candidate, surge
        await savepoint.rollback()  # releases the lock
    return None, surge


async def dispatch_order(order_id: uuid.UUID) -> DispatchResult:
    redis = get_redis()
    async with session_factory()() as session:
        async with session.begin():
            order = (
                await session.execute(select(Order).where(Order.id == order_id).with_for_update(skip_locked=True, key_share=True))
            ).scalar_one_or_none()
            if order is None:
                exists = await session.scalar(select(Order.id).where(Order.id == order_id))
                # Locked by someone else (another worker, an accept, a status change): look again shortly.
                return DispatchResult("locked", retry_in=0.5) if exists else DispatchResult("missing")
            if order.status != "READY" or order.rider_id is not None:
                return DispatchResult("not_needed")
            has_pending = await session.scalar(
                select(Offer.id).where(and_(Offer.order_id == order.id, Offer.status == "PENDING")).limit(1)
            )
            if has_pending:
                return DispatchResult("already_offered")

            order.dispatch_attempts += 1
            order.last_dispatch_at = utcnow()
            attempt = order.dispatch_attempts
            candidate, surge = await choose_rider(session, order)

            if candidate is None:
                delay = min(
                    settings.dispatch_retry_max_seconds,
                    settings.dispatch_retry_seconds * (1.5 ** min(attempt - 1, 6)),
                )
                session.add(
                    OrderEvent(
                        order_id=order.id,
                        type="no_rider_available",
                        data={"attempt": attempt, "retry_in_seconds": round(delay, 1), "surge": surge.as_dict()},
                    )
                )
                result = DispatchResult("no_rider", retry_in=delay, surge=surge.as_dict())
            else:
                rider_uuid = uuid.UUID(candidate.rider_id)
                row = (
                    await session.execute(
                        insert(Offer)
                        .values(
                            id=uuid.uuid4(),
                            order_id=order.id,
                            rider_id=rider_uuid,
                            status="PENDING",
                            expires_at=func.clock_timestamp() + timedelta(seconds=settings.offer_timeout_seconds),
                            distance_km=round(candidate.distance_km, 3),
                            score=round(candidate.score, 3),
                            batched=candidate.batched,
                            surge_level=surge.level,
                            attempt=attempt,
                        )
                        .returning(Offer.id, Offer.expires_at)
                    )
                ).one()
                session.add(
                    OrderEvent(
                        order_id=order.id,
                        type="offer_created",
                        data={
                            "offer_id": str(row.id),
                            "rider_id": candidate.rider_id,
                            "distance_km": round(candidate.distance_km, 3),
                            "batched": candidate.batched,
                            "batch_with": candidate.batch_with,
                            "surge": surge.as_dict(),
                            "attempt": attempt,
                        },
                    )
                )
                result = DispatchResult("offered", row.id, rider_uuid, surge=surge.as_dict())
                offer_payload = {
                    "type": "offer",
                    "offer_id": str(row.id),
                    "order_id": str(order.id),
                    "expires_at": iso(row.expires_at),
                    "expires_in_seconds": settings.offer_timeout_seconds,
                    "pickup": {"lat": order.pickup_lat, "lng": order.pickup_lng},
                    "dropoff": {"lat": order.dropoff_lat, "lng": order.dropoff_lng},
                    "distance_km": round(candidate.distance_km, 3),
                    "batched": candidate.batched,
                }

    # After commit: tell the rider and the customer.
    try:
        if result.outcome == "offered":
            await publish_rider_event(redis, result.rider_id, offer_payload)
            if attempt == 1:
                await publish_order_event(redis, order_id, "dispatch", extra={"dispatch": "offered_to_rider"})
        elif result.outcome == "no_rider" and attempt in (1, 5, 10, 20):
            await publish_order_event(redis, order_id, "dispatch", extra={"dispatch": "waiting_for_rider"})
    except Exception:  # notifications are best effort; the state is already committed
        log.warning("dispatch notification failed", exc_info=True)
    log.info(
        "dispatch",
        extra={"data": {"order_id": str(order_id), "outcome": result.outcome, "rider_id": str(result.rider_id) if result.rider_id else None, "attempt": attempt, "t": time.time()}},
    )
    return result
