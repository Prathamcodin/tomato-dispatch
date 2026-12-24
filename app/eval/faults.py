"""Break it yourself: accidents that anybody can cause, to watch what happens next. The start page has a button for each.

They exist in test mode only, and only test orders and test riders can have them. Nothing in the app knows about them: each
one leaves the database and Redis exactly as the real accident would, and what follows is the everyday code at work."""

import asyncio
import time
import uuid
from collections import Counter

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import keys
from app.core.config import settings
from app.core.db import get_session
from app.core.errors import Conflict, NotFound
from app.core.ratelimit import rate_limit
from app.core.redis import get_redis
from app.dispatch import queue
from app.dispatch.worker import dispatch_and_follow_up
from app.models import Offer, Order, Rider
from app.orders.service import apply_transition

router = APIRouter(prefix="/api/eval/break", tags=["Eval (break it yourself)"])
sparingly = Depends(rate_limit("eval_break", capacity=60, per_minute=60, by="ip"))

WORKERS = 20


async def _saved_as_ready_and_nothing_else(session: AsyncSession, order_id: uuid.UUID) -> None:
    """The food is ready, that is saved, and then the server dies: what comes after the commit never happens. The order is on
    no queue, and nobody is told."""
    async with session.begin():
        order = await session.scalar(select(Order).where(Order.id == order_id, Order.fleet.is_not(None)).with_for_update(key_share=True))
        if order is None:
            raise NotFound("No test order with that id", code="ORDER_NOT_FOUND")
        if order.status != "ACCEPTED":
            raise Conflict("Only an order that is being cooked can have this accident", code="NOT_COOKING", details={"status": order.status})
        await apply_transition(session, order, "READY", actor_role="restaurant", actor_id=order.restaurant_id)


@router.post("/server/{order_id}", summary="The food is ready, and the server dies before anybody hears of it")
async def server_dies(order_id: uuid.UUID, session: AsyncSession = Depends(get_session), _: None = sparingly) -> dict:
    """The READY row in Postgres is all that is left. A worker looks for such orders every second, and finds this one after
    two to four seconds."""
    await _saved_as_ready_and_nothing_else(session, order_id)
    return {"order_id": str(order_id), "status": "READY", "on_the_queue": False}


@router.post("/worker/{order_id}", summary="A dispatch worker takes the order, and dies with it")
async def worker_dies(order_id: uuid.UUID, session: AsyncSession = Depends(get_session), _: None = sparingly) -> dict:
    """The order counts as being looked at, and nobody looks. A search takes milliseconds, so after ten seconds the worker is
    given up, and another one looks for a rider."""
    await _saved_as_ready_and_nothing_else(session, order_id)
    await queue.begin(get_redis(), order_id)
    return {"order_id": str(order_id), "status": "READY", "on_the_queue": False}


@router.post("/dispatchers/{order_id}", summary="Twenty dispatchers look for a rider for the same order at once")
async def everybody_at_once(order_id: uuid.UUID, session: AsyncSession = Depends(get_session), _: None = sparingly) -> dict:
    """In production a queue makes sure that this does not happen. If it does, the row lock and the unique index still leave
    room for one offer only."""
    await _saved_as_ready_and_nothing_else(session, order_id)
    results = await asyncio.gather(*(dispatch_and_follow_up(order_id) for _ in range(WORKERS)))
    offers = await session.scalar(select(func.count()).select_from(Offer).where(Offer.order_id == order_id))
    return {"order_id": str(order_id), "dispatchers": WORKERS, "outcomes": Counter(r.outcome for r in results), "offers_made": offers}


@router.post("/phone/{rider_id}", summary="A rider's phone has been silent for a minute")
async def phone_dies(rider_id: uuid.UUID, session: AsyncSession = Depends(get_session), _: None = sparingly) -> dict:
    """Only the time of their last ping is changed. Within two seconds they are offline: they get no more offers, the one they
    have moves on, and whoever is waiting for food they carry is told. Their next ping brings them back."""
    if await session.scalar(select(Rider.id).where(Rider.id == rider_id, Rider.fleet.is_not(None))) is None:
        raise NotFound("No test rider with that id", code="RIDER_NOT_FOUND")
    silent_for = settings.rider_offline_after_seconds + 1
    # XX: whoever is offline already stays so.
    await get_redis().zadd(keys.RIDERS_SEEN, {str(rider_id): time.time() - silent_for}, xx=True)
    return {"rider_id": str(rider_id), "silent_for_seconds": silent_for}
