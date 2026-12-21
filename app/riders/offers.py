"""Offers from the rider's side: list, accept, decline.

Accepting is one transaction that takes locks in the same order as dispatch (order, then rider):
  1. lock the order row;
  2. UPDATE offer SET status='ACCEPTED' WHERE id=? AND rider_id=? AND status='PENDING'
     AND expires_at > clock_timestamp()        -> 0 rows: expired / taken / closed
  3. UPDATE riders SET active_orders = active_orders + 1
     WHERE id=? AND active_orders < capacity  -> 0 rows: rider is full
  4. UPDATE orders SET rider_id=? WHERE id=? AND rider_id IS NULL AND status='READY'
If any step changes 0 rows the whole transaction rolls back. On top of that, the database
itself refuses a second ACCEPTED offer per order (unique index) and a load above capacity
(CHECK constraint). The 30-second deadline is checked against the database clock, so a late
accept fails even if the expiry sweeper has not run yet.
"""

import math
import time
import uuid

from redis.exceptions import RedisError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import keys
from app.core.after import run_after_commit
from app.core.config import settings
from app.core.db import fetch
from app.core.errors import Conflict, NotFound
from app.core.redis import get_redis
from app.core.time import utcnow
from app.dispatch import queue
from app.models import Offer, Order, OrderEvent, Rider
from app.tracking.state import order_state, publish_order_event, publish_rider_event, save_order_state

# Every rider asks this about once a second, and nearly always the answer is "nothing". It is the most frequent request
# by far, so it skips the ORM (db.fetch): one indexed statement, on the partial index of open offers per rider.
OPEN_OFFERS = """
    SELECT f.id, f.order_id, f.status, f.expires_at, f.distance_km, f.batched, o.total,
           o.pickup_lat, o.pickup_lng, o.dropoff_lat, o.dropoff_lng, clock_timestamp() AS now
    FROM offers f JOIN orders o ON o.id = f.order_id
    WHERE f.rider_id = $1 AND f.status = 'PENDING' AND f.expires_at > clock_timestamp()
    ORDER BY f.created_at
"""


async def list_offers(rider_id: uuid.UUID) -> list[dict]:
    return [
        {
            "offer_id": str(row["id"]),
            "order_id": str(row["order_id"]),
            "status": row["status"],
            "expires_at": row["expires_at"],
            "expires_in_seconds": max(0, round((row["expires_at"] - row["now"]).total_seconds(), 1)),
            "pickup": {"lat": row["pickup_lat"], "lng": row["pickup_lng"]},
            "dropoff": {"lat": row["dropoff_lat"], "lng": row["dropoff_lng"]},
            "distance_km": row["distance_km"],
            "batched": row["batched"],
            "total": float(row["total"]),
        }
        for row in await fetch(OPEN_OFFERS, rider_id)
    ]


async def _close_offer(session: AsyncSession, offer_id: uuid.UUID, status: str, reason: str, *, in_time: bool = False) -> bool:
    """in_time: only if its deadline has not passed (a rider's answer); the sweeper and cancellations close it anyway."""
    result = await session.execute(
        update(Offer)
        .where(Offer.id == offer_id, Offer.status == "PENDING", *([Offer.expires_at > func.clock_timestamp()] if in_time else []))
        .values(status=status, responded_at=func.clock_timestamp(), close_reason=reason)
        .returning(Offer.id)
    )
    return result.first() is not None


async def _silent_for(redis, rider_id: uuid.UUID) -> float | None:
    """Seconds since this rider's last ping if that makes them offline, else None. Asked before any lock is taken; if
    Redis cannot say, the rider is believed (every safety check that matters is in Postgres)."""
    try:
        seen = await redis.zscore(keys.RIDERS_SEEN, str(rider_id))
    except (RedisError, OSError):
        return None
    silent = time.time() - seen if seen is not None else math.inf
    return silent if silent > settings.rider_offline_after_seconds else None


async def accept_offer(session: AsyncSession, rider_id: uuid.UUID, offer_id: uuid.UUID) -> dict:
    redis = get_redis()
    redispatch_reason: str | None = None
    error: Conflict | None = None
    silent = await _silent_for(redis, rider_id)

    async with session.begin():
        offer = await session.get(Offer, offer_id)
        if offer is None or offer.rider_id != rider_id:
            raise NotFound("No such offer for this rider", code="OFFER_NOT_FOUND")

        order = (
            await session.execute(
                select(Order).where(Order.id == offer.order_id).with_for_update(key_share=True).execution_options(populate_existing=True)
            )
        ).scalar_one()

        # Offline riders get no orders: nobody knows where they are. The presence sweep closes their offers every few
        # seconds; an accept that comes first is refused all the same, and the order moves on at once.
        offline = silent is not None and await _close_offer(session, offer_id, "EXPIRED", "rider_offline")
        if offline:
            session.add(OrderEvent(order_id=order.id, type="offer_expired", actor_role="rider", actor_id=rider_id,
                                   data={"offer_id": str(offer_id), "reason": "rider_offline"}))  # fmt: skip
            redispatch_reason = "offer_expired"
            silence = "ever" if math.isinf(silent or 0) else f"{silent:.0f} s"
            error = Conflict(f"You are offline (no location for {silence}): send your location, then take the next offer",
                             code="RIDER_OFFLINE", details={"offer_id": str(offer_id)})  # fmt: skip
        elif (
            await session.execute(
                update(Offer)
                .where(
                    Offer.id == offer_id,
                    Offer.rider_id == rider_id,
                    Offer.status == "PENDING",
                    Offer.expires_at > func.clock_timestamp(),
                )
                .values(status="ACCEPTED", responded_at=func.clock_timestamp())
                .returning(Offer.id)
            )
        ).first() is None:
            current = (
                await session.execute(
                    select(Offer.status, Offer.expires_at, func.clock_timestamp()).where(Offer.id == offer_id)
                )
            ).one()
            status, expires_at, db_now = current
            if status == "PENDING" and expires_at <= db_now:
                # Too late, and the sweeper has not got to it yet: expire it now and move on.
                await _close_offer(session, offer_id, "EXPIRED", "accepted_after_deadline")
                session.add(
                    OrderEvent(
                        order_id=order.id,
                        type="offer_expired",
                        actor_role="rider",
                        actor_id=rider_id,
                        data={"offer_id": str(offer_id), "reason": "accepted_after_deadline"},
                    )
                )
                redispatch_reason = "offer_expired"
                error = Conflict(
                    "This offer expired before it was accepted; the order has moved to another rider",
                    code="OFFER_EXPIRED",
                    details={"offer_id": str(offer_id), "expired_at": expires_at.isoformat()},
                )
            elif status == "EXPIRED":
                raise Conflict(
                    "This offer expired before it was accepted; the order has moved to another rider",
                    code="OFFER_EXPIRED",
                    details={"offer_id": str(offer_id), "expired_at": expires_at.isoformat()},
                )
            elif status == "ACCEPTED":
                raise Conflict("You already accepted this offer", code="OFFER_ALREADY_ACCEPTED",
                               details={"offer_id": str(offer_id), "order_id": str(order.id)})
            else:
                raise Conflict(f"This offer is {status.lower()}", code="OFFER_NOT_AVAILABLE",
                               details={"offer_id": str(offer_id), "offer_status": status})
        elif order.status != "READY" or order.rider_id is not None:
            # The order was cancelled (or otherwise moved on) while the offer was open.
            raise Conflict("This order is no longer available", code="ORDER_NOT_AVAILABLE",
                           details={"order_status": order.status})
        else:
            loaded = await session.execute(
                update(Rider)
                .where(Rider.id == rider_id, Rider.active_orders < Rider.capacity)
                .values(active_orders=Rider.active_orders + 1)
                .returning(Rider.active_orders, Rider.capacity)
            )
            load = loaded.first()
            if load is None:
                raise Conflict("You are already carrying as many orders as you can", code="RIDER_AT_CAPACITY")
            assigned = await session.execute(
                update(Order)
                .where(Order.id == order.id, Order.rider_id.is_(None), Order.status == "READY")
                .values(rider_id=rider_id, assigned_at=utcnow(), version=Order.version + 1, updated_at=utcnow())
                .returning(Order.id)
            )
            if assigned.first() is None:
                raise Conflict("This order was just assigned to someone else", code="ORDER_ALREADY_ASSIGNED")
            session.add(
                OrderEvent(
                    order_id=order.id,
                    type="rider_assigned",
                    actor_role="rider",
                    actor_id=rider_id,
                    data={"offer_id": str(offer_id), "rider_load": load.active_orders, "capacity": load.capacity},
                )
            )

    if error is not None:
        reason = redispatch_reason or "offer_closed"
        await run_after_commit(
            "late accept",
            [lambda: queue.enqueue(redis, order.id, reason), lambda: queue.wake_rider(redis, rider_id, reason)],
        )
        raise error

    # Committed: refresh caches and notify everyone watching.
    fresh = await session.get(Order, order.id, populate_existing=True)
    assert fresh is not None
    assigned_event = {"type": "assigned", "offer_id": str(offer_id), "order_id": str(fresh.id)}
    await run_after_commit(
        "accept",
        [
            lambda: redis.sadd(keys.rider_orders(rider_id), str(fresh.id)),
            lambda: save_order_state(redis, fresh),
            lambda: publish_order_event(redis, fresh.id, "assigned", state=order_state(fresh)),
            lambda: publish_rider_event(redis, rider_id, assigned_event),
        ],
    )
    return {"offer_id": str(offer_id), "order_id": str(fresh.id), "rider_id": str(rider_id), "status": "ACCEPTED", "order": fresh}


async def decline_offer(session: AsyncSession, rider_id: uuid.UUID, offer_id: uuid.UUID) -> dict:
    """Like the accept, a decline counts only inside the 30 s. Afterwards the offer has expired, whatever the rider says,
    and the answer is the same 409 OFFER_EXPIRED an accept would get."""
    redis = get_redis()
    late: Conflict | None = None
    async with session.begin():
        offer = await session.get(Offer, offer_id, with_for_update={"key_share": True})
        if offer is None or offer.rider_id != rider_id:
            raise NotFound("No such offer for this rider", code="OFFER_NOT_FOUND")
        order_id = offer.order_id
        if await _close_offer(session, offer_id, "DECLINED", "declined_by_rider", in_time=True):
            event, reason = "offer_declined", "offer_declined"
        elif offer.status == "PENDING":  # past its deadline, and the sweeper has not got to it yet: it expired now
            await _close_offer(session, offer_id, "EXPIRED", "answered_after_deadline")
            event, reason = "offer_expired", "offer_expired"
            late = Conflict("This offer expired before it was declined", code="OFFER_EXPIRED",
                            details={"offer_id": str(offer_id), "expired_at": offer.expires_at.isoformat()})  # fmt: skip
        elif offer.status == "EXPIRED":
            raise Conflict("This offer expired before it was declined", code="OFFER_EXPIRED",
                           details={"offer_id": str(offer_id), "expired_at": offer.expires_at.isoformat()})  # fmt: skip
        else:
            raise Conflict(f"This offer is already {offer.status.lower()}", code="OFFER_NOT_AVAILABLE",
                           details={"offer_id": str(offer_id), "offer_status": offer.status})  # fmt: skip
        data = {"offer_id": str(offer_id)} | ({"reason": "answered_after_deadline"} if late else {})
        session.add(OrderEvent(order_id=order_id, type=event, actor_role="rider", actor_id=rider_id, data=data))
    await run_after_commit(
        "decline", [lambda: queue.enqueue(redis, order_id, reason), lambda: queue.wake_rider(redis, rider_id, reason)]
    )
    if late is not None:
        raise late
    return {"offer_id": str(offer_id), "order_id": str(order_id), "status": "DECLINED"}
