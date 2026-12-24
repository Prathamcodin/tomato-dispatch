"""The public live map, /live: watch the dispatcher work without an account. Test mode only (EVAL_MODE=true).

It shows people the test hook made up and nobody else: they have no email address, and everybody who signs up has one.
No ids and no names leave the server, so what is seen here cannot be used anywhere else. The admin's map stays private.
"""

import asyncio
import time

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.db import any_of, get_read_session
from app.core.ratelimit import rate_limit
from app.models import Order, User
from app.ops import router as ops

router = APIRouter(prefix="/api/live", tags=["Live map (test mode)"])

FRESH_SECONDS = 1.5
NUMBERS = ("orders_by_status", "riders_online", "open_offers", "avg_seconds_ready_to_assigned", "first_offer_ms", "invariants", "dispatch_queue")


class _Latest:
    """However many people watch, the database is asked once per 1.5 seconds."""

    def __init__(self) -> None:
        self.made_at, self.view = 0.0, {}
        self.lock = asyncio.Lock()


latest = _Latest()


async def _test_riders(session: AsyncSession, ids: list[str]) -> set[str]:
    rows = await session.scalars(select(User.id).where(User.id == any_of(ids), User.email.is_(None)))
    return {str(i) for i in rows}


async def _test_orders(session: AsyncSession, ids: list[str]) -> set[str]:
    """Orders between a made-up customer and a made-up restaurant."""
    customer, restaurant = aliased(User), aliased(User)
    rows = await session.scalars(
        select(Order.id)
        .join(customer, customer.id == Order.customer_id)
        .join(restaurant, restaurant.id == Order.restaurant_id)
        .where(Order.id == any_of(ids), customer.email.is_(None), restaurant.email.is_(None))
    )
    return {str(i) for i in rows}


async def _look(session: AsyncSession) -> dict:
    numbers = await ops.overview(None, session)
    riders = (await ops.riders(None, session))["riders"]
    everybody = {"offset": 0, "restaurant_id": None, "fleet": None}
    orders = (await ops.active_orders(limit=500, **everybody, _=None, session=session))["orders"]
    shown_riders = await _test_riders(session, [r["id"] for r in riders]) if riders else set()
    shown_orders = await _test_orders(session, [o["id"] for o in orders]) if orders else set()
    number_of = {r["id"]: n for n, r in enumerate((r for r in riders if r["id"] in shown_riders), start=1)}
    return {
        "numbers": {name: numbers[name] for name in NUMBERS},
        "riders": [
            {"id": number_of[r["id"]], "name": f"Rider {number_of[r['id']]}",
             **{k: r[k] for k in ("lat", "lng", "speed_kmh", "active_orders", "open_offers", "capacity")}}
            for r in riders if r["id"] in number_of
        ],
        "orders": [
            {"rider_id": number_of.get(o["rider_id"]), "has_rider": o["rider_id"] is not None,
             **{k: o[k] for k in ("status", "has_open_offer", "pickup", "dropoff")}}
            for o in orders if o["id"] in shown_orders
        ],
    }  # fmt: skip


@router.get("/map", summary="Test riders and orders on the map right now, without ids or names")
async def live_map(
    session: AsyncSession = Depends(get_read_session),
    _: None = Depends(rate_limit("live", capacity=60, per_minute=120, by="ip")),
) -> dict:
    """What the page at `/live` shows. No login. At most 1.5 seconds old."""
    if time.monotonic() - latest.made_at > FRESH_SECONDS:
        async with latest.lock:
            if time.monotonic() - latest.made_at > FRESH_SECONDS:
                latest.view = await _look(session)
                latest.made_at = time.monotonic()
    return latest.view
