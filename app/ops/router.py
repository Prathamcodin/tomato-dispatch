"""Operations views for admins: live overview, delay reasons, riders on the map, surge by area."""

import time
import uuid
from collections import Counter
from datetime import timedelta

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import keys
from app.core.config import settings
from app.core.db import get_session
from app.core.geo import haversine_km
from app.core.redis import get_redis
from app.core.security import Principal, require_roles
from app.core.time import utcnow
from app.dispatch import queue, scoring
from app.models import Offer, Order, OrderEvent, Rider
from app.orders import service as orders
from app.riders.locations import nearby_online_riders, online_rider_count
from app.schemas import ErrorResponse, OrderOut, TakeBackIn
from app.support.delays import classify
from app.tracking.hub import hub
from app.tracking.state import load_riders

router = APIRouter(prefix="/api/ops", tags=["Ops (admin)"])
admin_only = require_roles("admin")


@router.get("/overview", summary="Live numbers for the last 24 hours: orders, offers, riders, dispatch queue")
async def overview(_: Principal = Depends(admin_only), session: AsyncSession = Depends(get_session)) -> dict:
    redis = get_redis()
    since = utcnow() - timedelta(hours=24)  # so this stays quick however long the history gets
    recent_orders, recent_offers = Order.created_at > since, Offer.created_at > since
    by_status = dict((await session.execute(select(Order.status, func.count()).where(recent_orders).group_by(Order.status))).all())
    open_offers = await session.scalar(select(func.count()).select_from(Offer).where(Offer.status == "PENDING"))
    offer_outcomes = dict((await session.execute(select(Offer.status, func.count()).where(recent_offers).group_by(Offer.status))).all())
    avg_assign = await session.scalar(
        select(func.avg(func.extract("epoch", Order.assigned_at - Order.ready_at))).where(recent_orders, Order.assigned_at.is_not(None))
    )
    refunds_due = await session.scalar(
        select(func.count()).select_from(Order).where(recent_orders, Order.payment_status == "REFUND_DUE")
    )
    double_assigned = await session.scalar(
        select(func.count()).select_from(
            select(Offer.order_id)
            .where(recent_offers, Offer.status == "ACCEPTED")
            .group_by(Offer.order_id)
            .having(func.count() > 1)
            .subquery()
        )
    )
    over_capacity = await session.scalar(select(func.count()).select_from(Rider).where(Rider.active_orders > Rider.capacity))
    return {
        "orders_by_status": by_status,
        "refunds_due": refunds_due or 0,
        "riders_online": await online_rider_count(redis),
        "open_offers": open_offers or 0,
        "offers_by_outcome": offer_outcomes,
        "avg_seconds_ready_to_assigned": round(float(avg_assign), 1) if avg_assign is not None else None,
        "invariants": {"orders_with_two_accepted_offers": double_assigned or 0, "riders_over_capacity": over_capacity or 0},
        "dispatch_queue": await queue.stats(redis),
        "live_tracking_connections_this_process": hub.connections,
    }


@router.get("/delays", summary="Late and at-risk orders with their classified delay reasons")
async def delays(
    include_on_time: bool = Query(default=False),
    limit: int = Query(default=200, ge=1, le=1000),
    _: Principal = Depends(admin_only),
    session: AsyncSession = Depends(get_session),
) -> dict:
    active = list(
        (
            await session.scalars(
                select(Order)
                .where(Order.status.in_(("PLACED", "ACCEPTED", "READY", "PICKED_UP")))
                .order_by(Order.created_at)
                .limit(limit)
            )
        ).all()
    )
    events_by_order: dict[uuid.UUID, list[OrderEvent]] = {}
    if active:
        rows = await session.scalars(
            select(OrderEvent).where(OrderEvent.order_id.in_([o.id for o in active])).order_by(OrderEvent.created_at)
        )
        for event in rows:
            events_by_order.setdefault(event.order_id, []).append(event)
    riders = await load_riders(get_redis(), [o.rider_id for o in active if o.rider_id])
    now = time.time()
    results, causes = [], Counter()
    for order in active:
        report = classify(order, events_by_order.get(order.id, []), riders.get(str(order.rider_id)), now)
        if not include_on_time and not (report["is_late"] or report["at_risk"]):
            continue
        if report["primary"]:
            causes[report["primary"]["code"]] += 1
        results.append({"order_id": str(order.id), "status": order.status, **{k: v for k, v in report.items() if k != "promised_at_iso"}})
    return {"count": len(results), "primary_causes": dict(causes.most_common()), "orders": results}


@router.get("/riders", summary="Online riders with position and load (for a live map)")
async def riders(_: Principal = Depends(admin_only), session: AsyncSession = Depends(get_session)) -> dict:
    redis = get_redis()
    cutoff = time.time() - settings.rider_offline_after_seconds
    online_ids = await redis.zrangebyscore(keys.RIDERS_SEEN, cutoff, "+inf")
    loads = {}
    if online_ids:
        rows = await session.execute(select(Rider).where(Rider.id.in_([uuid.UUID(r) for r in online_ids])))
        loads = {str(r.id): r for r in rows.scalars()}
    offers = await session.execute(select(Offer.rider_id, func.count()).where(Offer.status == "PENDING").group_by(Offer.rider_id))
    open_offers = {str(rider_id): count for rider_id, count in offers}
    locations = await load_riders(redis, online_ids)
    out = []
    for rider_id in online_ids:
        location, rider = locations.get(rider_id), loads.get(rider_id)
        if location and rider:
            out.append({"id": rider_id, "name": rider.name, "lat": location["lat"], "lng": location["lng"],
                        "speed_kmh": location["speed_kmh"], "active_orders": rider.active_orders,
                        "open_offers": open_offers.get(rider_id, 0), "capacity": rider.capacity, "fleet": rider.fleet})
    return {"count": len(out), "riders": out}


@router.get("/orders", summary="Active orders with pickup, drop-off and rider (for a live map)")
async def active_orders(
    limit: int = Query(default=500, ge=1, le=2000),
    _: Principal = Depends(admin_only),
    session: AsyncSession = Depends(get_session),
) -> dict:
    rows = await session.scalars(
        select(Order).where(Order.status.in_(("PLACED", "ACCEPTED", "READY", "PICKED_UP"))).order_by(Order.created_at.desc()).limit(limit)
    )
    offered = set(await session.scalars(select(Offer.order_id).where(Offer.status == "PENDING")))
    return {
        "orders": [
            {
                "id": str(o.id),
                "status": o.status,
                "rider_id": str(o.rider_id) if o.rider_id else None,
                "ready_at": o.ready_at,
                "has_open_offer": o.id in offered,
                "fleet": o.fleet,
                "pickup": {"lat": o.pickup_lat, "lng": o.pickup_lng},
                "dropoff": {"lat": o.dropoff_lat, "lng": o.dropoff_lng},
            }
            for o in rows
        ]
    }


@router.get("/surge", summary="Demand vs free riders around a point")
async def surge(
    lat: float = Query(ge=-85, le=85),
    lng: float = Query(ge=-180, le=180),
    _: Principal = Depends(admin_only),
    session: AsyncSession = Depends(get_session),
) -> dict:
    nearby = await nearby_online_riders(get_redis(), lat, lng, scoring.SURGE_AREA_KM)
    supply = await session.scalar(
        select(func.count()).select_from(Rider).where(Rider.id.in_([r.id for r in nearby]), Rider.active_orders < Rider.capacity)
    )
    waiting = await session.execute(select(Order.pickup_lat, Order.pickup_lng).where(Order.status == "READY", Order.rider_id.is_(None)))
    demand = sum(1 for plat, plng in waiting if haversine_km(lat, lng, plat, plng) <= scoring.SURGE_AREA_KM)
    return {"area_km": scoring.SURGE_AREA_KM, **scoring.surge_level(demand, supply or 0).as_dict()}


@router.post(
    "/orders/{order_id}/take-back",
    response_model=OrderOut,
    summary="Take an accepted order back from its rider and find another one",
    responses={404: {"model": ErrorResponse}, 409: {"model": ErrorResponse, "description": "Not waiting for pickup by a rider"}},
)
async def take_back(
    order_id: uuid.UUID,
    body: TakeBackIn | None = None,
    principal: Principal = Depends(admin_only),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """For a rider who accepted and then cannot collect the food (dead phone, breakdown): `/api/ops/delays`
    shows them as RIDER_OFFLINE. The system never moves an accepted order by itself."""
    return await orders.order_view(await orders.take_back(session, principal, order_id, body.reason if body else None))
