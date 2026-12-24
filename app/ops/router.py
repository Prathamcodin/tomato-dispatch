"""Operations views for admins: live overview, delay reasons, riders on the map, surge by area."""

import time
import uuid
from collections import Counter
from datetime import timedelta

from fastapi import APIRouter, Depends, Header, Query
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import any_of, get_read_session, get_session
from app.core.ratelimit import rate_limit
from app.core.redis import get_redis
from app.core.security import Principal, require_roles
from app.core.time import utcnow
from app.dispatch import queue, scoring, timing
from app.dispatch.engine import fleets_waiting_near, free_riders, reach_km
from app.dispatch.fleets import EVERYBODY, works_with
from app.dispatch.route import ACTIVE
from app.models import Offer, Order, OrderEvent, Rider, owes_refund, still_open
from app.orders import service as orders
from app.riders.locations import everybody_online, nearby_online_riders, online_rider_count
from app.schemas import ErrorResponse, OrderOut, TakeBackIn
from app.support.delays import classify
from app.tracking.hub import hub
from app.tracking.state import load_riders

# Limited, because the password of a login that may only look (VIEWER_EMAIL) can be a public one. The map asks 90 times a minute
router = APIRouter(prefix="/api/ops", tags=["Ops (admin)"], dependencies=[Depends(rate_limit("ops", capacity=120, per_minute=300, by="ip"))])
admin_only = require_roles("admin")


@router.get("/overview", summary="Live numbers for the last 24 hours: orders, offers, riders, dispatch queue")
async def overview(_: Principal = Depends(admin_only), session: AsyncSession = Depends(get_read_session)) -> dict:
    redis = get_redis()
    since = utcnow() - timedelta(hours=24)  # so this stays quick however long the history gets
    recent_orders, recent_offers = Order.created_at > since, Offer.created_at > since
    by_status = dict((await session.execute(select(Order.status, func.count()).where(recent_orders).group_by(Order.status))).all())
    open_offers = await session.scalar(select(func.count()).select_from(Offer).where(still_open()))
    offer_outcomes = dict((await session.execute(select(Offer.status, func.count()).where(recent_offers).group_by(Offer.status))).all())
    avg_assign = await session.scalar(
        select(func.avg(func.extract("epoch", Order.assigned_at - Order.ready_at))).where(recent_orders, Order.assigned_at.is_not(None))
    )
    refunds_due, refund_amount = (
        await session.execute(
            select(func.count(), func.coalesce(func.sum(Order.refund_due), 0)).where(owes_refund())  # all of them, however old
        )
    ).one()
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
    first_offers = (await timing.summary(redis))["ready_to_first_offer_ms"]
    return {
        "orders_by_status": by_status,
        "refunds_due": refunds_due,  # which ones: GET /api/orders?refund_due=true
        "refund_amount_due": float(refund_amount),
        "riders_online": await online_rider_count(redis),
        "open_offers": open_offers or 0,
        "offers_by_outcome": offer_outcomes,
        "avg_seconds_ready_to_assigned": round(float(avg_assign), 1) if avg_assign is not None else None,
        "first_offer_ms": first_offers["p50"] if first_offers else None,  # median; the rest is in GET /api/ops/dispatch
        "invariants": {"orders_with_two_accepted_offers": double_assigned or 0, "riders_over_capacity": over_capacity or 0},
        "dispatch_queue": await queue.stats(redis),
        "live_tracking_connections_this_process": hub.connections,
    }


def _only(restaurant_id: uuid.UUID | None, fleet: str | None) -> list:
    """On a server where many people test, everybody finds their own orders."""
    return [Order.restaurant_id == restaurant_id] * (restaurant_id is not None) + [Order.fleet == fleet] * (fleet is not None)


async def _late(session: AsyncSession, query: Select, limit: int, *, on_time_too: bool = False) -> dict:
    """Classify the first `limit` orders of the query and keep the late ones."""
    found = list((await session.scalars(query.limit(limit + 1))).all())
    checked, truncated = found[:limit], len(found) > limit
    events_by_order: dict[uuid.UUID, list[OrderEvent]] = {}
    if checked:
        rows = await session.scalars(
            select(OrderEvent).where(OrderEvent.order_id.in_([o.id for o in checked])).order_by(OrderEvent.created_at)
        )
        for event in rows:
            events_by_order.setdefault(event.order_id, []).append(event)
    riders = await load_riders(get_redis(), [o.rider_id for o in checked if o.rider_id and o.status in ACTIVE])
    now, results, causes = time.time(), [], Counter()
    for order in checked:
        rider = riders.get(str(order.rider_id)) if order.status in ACTIVE else None
        report = classify(order, events_by_order.get(order.id, []), rider, now)
        if not on_time_too and not (report["is_late"] or report["at_risk"]):
            continue
        if report["primary"]:
            causes[report["primary"]["code"]] += 1
        results.append({"order_id": str(order.id), "status": order.status, **{k: v for k, v in report.items() if k != "promised_at_iso"}})
    return {"count": len(results), "primary_causes": dict(causes.most_common()), "truncated": truncated, "orders": results}


@router.get("/delays", summary="Late and at-risk orders with their classified delay reasons, before and after delivery")
async def delays(
    include_on_time: bool = Query(default=False, description="List every open order, not only late and at-risk ones"),
    delivered_hours: int = Query(default=24, ge=0, le=168, description="How far back to look for late deliveries"),
    limit: int = Query(default=200, ge=1, le=1000, description="The most orders to look at, open and delivered each"),
    offset: int = Query(default=0, ge=0, le=100_000, description="Skip so many open orders"),
    restaurant_id: uuid.UUID | None = Query(default=None, description="Only this restaurant's"),
    fleet: str | None = Query(default=None, max_length=32, description="Only this test run's (the `fleet` in /api/ops/orders)"),
    _: Principal = Depends(admin_only),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    """`orders` are the open ones, to act on. The one promised earliest comes first, and orders still waiting for their
    payment come last: nobody is cooking those. `delivered_late` holds the late deliveries of the last hours, newest
    first. `truncated` says that there were more than `limit` to look at."""
    only = _only(restaurant_id, fleet)
    open_orders = (
        select(Order)
        .where(Order.status.in_(("PLACED", "ACCEPTED", *ACTIVE)), *only)
        .order_by(Order.payment_status != "PAID", Order.promised_at, Order.id)
        .offset(offset)
    )
    since = utcnow() - timedelta(hours=delivered_hours)
    delivered_late = (
        select(Order)
        .where(Order.status == "DELIVERED", Order.delivered_at > Order.promised_at, Order.delivered_at > since)
        .where(Order.updated_at > since, *only)  # the first says nothing new, but there is an index on it
        .order_by(Order.delivered_at.desc())
    )
    return {
        **await _late(session, open_orders, limit, on_time_too=include_on_time),
        "delivered_late": {"hours": delivered_hours, **await _late(session, delivered_late, limit)},
    }


@router.get("/dispatch", summary="How fast is dispatch? READY to first offer, stage by stage")
async def dispatch_speed(_: Principal = Depends(admin_only), session: AsyncSession = Depends(get_read_session)) -> dict:
    """First offers of the last thousand orders, in milliseconds, explained in app/dispatch/timing.py: the stage with the
    largest p95 is where to look first. ready_to_assigned_ms covers every order a rider took in the last 24 hours,
    however long it waited, from the food being ready to a rider accepting it: the time riders take to answer is in it.

    today counts the work. About one search per order is what it should be; many more mean that workers get in each
    other's way. queue says what waits right now, and for how long: if oldest_queued_seconds grows, add a worker."""
    redis = get_redis()
    waits = (
        select(func.extract("epoch", Order.assigned_at - Order.ready_at).label("seconds"))
        .where(Order.assigned_at.is_not(None), Order.ready_at.is_not(None), Order.created_at > utcnow() - timedelta(hours=24))
        .order_by(Order.assigned_at.desc())
        .limit(5000)
        .subquery()
    )
    shares = {f"p{round(share * 100)}": func.percentile_cont(share).within_group(waits.c.seconds) for share in (0.5, 0.95, 0.99)}
    columns = {"orders": func.count(), **shares, "max": func.max(waits.c.seconds)}
    row = (await session.execute(select(*(column.label(name) for name, column in columns.items())))).one()._mapping
    assigned = {name: row[name] if name == "orders" else round(float(row[name]) * 1000) for name in columns if row[name] is not None}
    return {**await timing.summary(redis), "ready_to_assigned_ms": assigned, "queue": await queue.stats(redis)}


@router.get("/riders", summary="Online riders with position and load (for a live map)")
async def riders(_: Principal = Depends(admin_only), session: AsyncSession = Depends(get_read_session)) -> dict:
    online = await everybody_online(get_redis())
    open_offers = dict((await session.execute(select(Offer.rider_id, func.count()).where(still_open()).group_by(Offer.rider_id))).all())
    load = select(Rider.id, Rider.name, Rider.active_orders, Rider.capacity, Rider.fleet).where(Rider.id == any_of(online))
    out = [
        {"id": str(rider.id), "name": rider.name, **online[str(rider.id)], "active_orders": rider.active_orders,
         "open_offers": open_offers.get(rider.id, 0), "capacity": rider.capacity, "fleet": rider.fleet}
        for rider in (await session.execute(load) if online else ())
    ]  # fmt: skip
    return {"count": len(out), "riders": out}


@router.get("/orders", summary="Active orders with pickup, drop-off and rider (for a live map)")
async def active_orders(
    limit: int = Query(default=500, ge=1, le=2000),
    offset: int = Query(default=0, ge=0, le=100_000),
    restaurant_id: uuid.UUID | None = Query(default=None, description="Only this restaurant's"),
    fleet: str | None = Query(default=None, max_length=32, description="Only this test run's"),
    _: Principal = Depends(admin_only),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    """The newest first. `next_offset` is where the next page begins, or null after the last one."""
    open_orders = select(Order).where(Order.status.in_(("PLACED", "ACCEPTED", "READY", "PICKED_UP")), *_only(restaurant_id, fleet))
    found = (await session.scalars(open_orders.order_by(Order.created_at.desc(), Order.id).offset(offset).limit(limit + 1))).all()
    rows, more = found[:limit], len(found) > limit
    offered = set(await session.scalars(select(Offer.order_id).where(still_open())))
    return {
        "orders": [
            {
                "id": str(o.id),
                "status": o.status,
                "rider_id": str(o.rider_id) if o.rider_id else None,
                "ready_at": o.ready_at,
                "has_open_offer": o.id in offered,
                "reach_km": o.reach_km or reach_km("normal"),  # riders up to here can get it
                "fleet": o.fleet,
                "pickup": {"lat": o.pickup_lat, "lng": o.pickup_lng},
                "dropoff": {"lat": o.dropoff_lat, "lng": o.dropoff_lng},
            }
            for o in rows
        ],
        "next_offset": offset + limit if more else None,
    }


@router.get("/surge", summary="Demand vs free riders around a point")
async def surge(
    lat: float = Query(ge=-85, le=85),
    lng: float = Query(ge=-180, le=180),
    _: Principal = Depends(admin_only),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    """The numbers at the top are for everybody around here together (`scope`: citywide), and decide nothing. Dispatch only
    counts the riders who may take an order: each test run is a world of its own (app/dispatch/fleets.py). `fleets` has the
    numbers it decides by, for every fleet with orders waiting here, the greatest need first. `fleet: null` is the real city."""
    nearby = await nearby_online_riders(get_redis(), lat, lng, scoring.SURGE_AREA_KM)
    riders = [room.fleet for room in (await free_riders(session, [r.id for r in nearby], EVERYBODY)).values()]
    waiting = await fleets_waiting_near(session, lat, lng, scoring.SURGE_AREA_KM, EVERYBODY)
    fleets = [
        {"fleet": fleet, **scoring.surge_level(sum(works_with(f, fleet) for f in waiting), sum(works_with(f, fleet) for f in riders)).as_dict()}
        for fleet in set(waiting)
    ]
    fleets.sort(key=lambda row: (-row["ratio"], -row["demand"], row["fleet"] or ""))
    return {
        "area_km": scoring.SURGE_AREA_KM,
        "scope": "citywide",
        **scoring.surge_level(len(waiting), len(riders)).as_dict(),
        "fleets": fleets[:50],
    }


@router.post(
    "/orders/{order_id}/take-back",
    response_model=OrderOut,
    summary="Take an accepted order back from its rider and find another one",
    responses={
        400: {"model": ErrorResponse, "description": "FROM_WHOM_REQUIRED: neither rider_id nor an Idempotency-Key"},
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse, "description": "NOT_AWAITING_PICKUP, or NOT_THEIR_ORDER: that rider does not have it"},
    },
)
async def take_back(
    order_id: uuid.UUID,
    body: TakeBackIn | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=255),
    principal: Principal = Depends(admin_only),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """For a rider who accepted and then cannot collect the food (dead phone, breakdown): `/api/ops/delays`
    shows them as RIDER_OFFLINE. The system never moves an accepted order by itself.

    Say from whom (`rider_id`), or send an `Idempotency-Key`: otherwise a repeat that arrives late would take the order from
    the rider who has it by then. A repeat changes nothing and gets the order as it is now."""
    body = body or TakeBackIn()
    order = await orders.take_back(session, principal, order_id, body.reason, rider_id=body.rider_id, key=(idempotency_key or "").strip() or None)
    return await orders.order_view(order, principal)
