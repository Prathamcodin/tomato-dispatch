import asyncio
import json
import logging
import time
import uuid

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import keys
from app.core.db import fetch, get_read_session, get_session
from app.core.errors import Forbidden, NotFound
from app.core.ratelimit import rate_limit
from app.core.redis import get_redis
from app.core.security import Principal, current_principal, current_principal_stream
from app.core.time import iso
from app.dispatch.route import plan_route
from app.models import Offer, Rider, still_open
from app.orders.service import order_view
from app.riders import locations, offers
from app.schemas import (
    AcceptOut,
    DeclineOut,
    ErrorResponse,
    LocationPing,
    OffersOut,
    PingOut,
    RiderStatusOut,
)
from app.tracking.hub import ALIVE_EVERY_SECONDS, THE_END, TOKEN_EXPIRED, LastEventId, event_id, hub, sse_event
from app.tracking.state import get_rider_location, public_rider

router = APIRouter(prefix="/api/riders", tags=["Riders"])
log = logging.getLogger("tomato.riders")

ERRORS = {
    401: {"model": ErrorResponse, "description": "Missing or invalid token"},
    403: {"model": ErrorResponse, "description": "Not this rider"},
    404: {"model": ErrorResponse, "description": "Not found"},
}


def ensure_self(principal: Principal, rider_id: uuid.UUID) -> None:
    if principal.is_admin:
        return
    if principal.role != "rider" or principal.id != rider_id:
        raise Forbidden("You can only act as yourself", code="NOT_THIS_RIDER")


@router.get("/{rider_id}", response_model=RiderStatusOut, summary="Rider status: online/offline, load, position", responses=ERRORS)
async def rider_status(
    rider_id: uuid.UUID,
    principal: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    ensure_self(principal, rider_id)
    rider = await session.get(Rider, rider_id)
    if rider is None:
        raise NotFound("Rider not found", code="RIDER_NOT_FOUND")
    open_offers = await session.scalar(
        select(func.count()).select_from(Offer).where(Offer.rider_id == rider_id, still_open())
    )
    location = await get_rider_location(get_redis(), rider_id)
    stops = plan_route((location["lat"], location["lng"]), location["orders"]) if location else []
    return {
        "id": str(rider.id),
        "name": rider.name,
        "status": "online" if location and location["online"] else "offline",
        "capacity": rider.capacity,
        "active_orders": rider.active_orders,
        "open_offers": open_offers or 0,
        "location": public_rider(location),
        "last_seen_seconds_ago": location["seconds_since_ping"] if location else None,
        "route": [{"order_id": s.order_id, "type": s.kind, "lat": s.point[0], "lng": s.point[1]} for s in stops],
    }


@router.post(
    "/{rider_id}/location",
    response_model=PingOut,
    summary="Location ping (send every ~5 s)",
    responses={**ERRORS, 429: {"model": ErrorResponse, "description": "Pinging too fast"}},
)
async def post_location(
    rider_id: uuid.UUID,
    ping: LocationPing,
    principal: Principal = Depends(current_principal),
    _: None = Depends(rate_limit("location", capacity=50, per_minute=600)),
) -> dict:
    """Stored in Redis only (GEO set + last-seen time); a rider who stays silent for 60 seconds
    goes offline and stops getting offers. Customers tracking this rider's orders get the new
    position and ETA immediately."""
    ensure_self(principal, rider_id)
    if principal.is_admin and not await fetch("SELECT 1 FROM riders WHERE id = $1", rider_id):  # a rider's own token says enough
        raise NotFound("Rider not found", code="RIDER_NOT_FOUND")
    result = await locations.record_ping(get_redis(), rider_id, ping.lat, ping.lng, ping.speed_kmh, ping.heading)
    return {
        "rider_id": result.rider_id,
        "status": "online",
        "lat": result.lat,
        "lng": result.lng,
        "speed_kmh": round(result.speed_kmh, 1),
        "active_orders": len(result.active_orders),
        "received_at": iso(result.ts),
    }


@router.get("/{rider_id}/offers", response_model=OffersOut, summary="Open offers for this rider", responses=ERRORS)
async def list_offers(rider_id: uuid.UUID, principal: Principal = Depends(current_principal)) -> dict:
    ensure_self(principal, rider_id)
    return {"offers": await offers.list_offers(rider_id)}


@router.post(
    "/{rider_id}/offers/{offer_id}/accept",
    response_model=AcceptOut,
    summary="Accept an offer (within 30 seconds)",
    responses={
        **ERRORS,
        409: {
            "model": ErrorResponse,
            "description": "OFFER_EXPIRED (too late: the order has moved on), OFFER_ALREADY_ACCEPTED, "
            "OFFER_NOT_AVAILABLE, ORDER_NOT_AVAILABLE or RIDER_AT_CAPACITY",
        },
    },
)
async def accept_offer(
    rider_id: uuid.UUID,
    offer_id: uuid.UUID,
    principal: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    ensure_self(principal, rider_id)
    result = await offers.accept_offer(session, rider_id, offer_id)
    result["order"] = await order_view(result["order"], principal)
    return result


@router.post(
    "/{rider_id}/offers/{offer_id}/decline",
    response_model=DeclineOut,
    summary="Decline an offer (the order moves to the next rider at once)",
    responses={**ERRORS, 409: {"model": ErrorResponse, "description": "Offer no longer open"}},
)
async def decline_offer(
    rider_id: uuid.UUID,
    offer_id: uuid.UUID,
    principal: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    ensure_self(principal, rider_id)
    return await offers.decline_offer(session, rider_id, offer_id)


@router.get(
    "/{rider_id}/stream",
    summary="Rider's live feed of offers (Server-Sent Events)",
    response_class=StreamingResponse,
    responses={
        200: {"content": {"text/event-stream": {}}},
        204: {"description": "Stay away: this stream was closed because you opened newer ones (`Last-Event-ID: end`)"},
        **ERRORS,
    },
)
async def rider_stream(
    rider_id: uuid.UUID,
    request: Request,
    principal: Principal = Depends(current_principal_stream),
    session: AsyncSession = Depends(get_read_session),
    _: None = Depends(rate_limit("streams", capacity=300, per_minute=600)),
    last_event_id: LastEventId = None,
) -> Response:
    """Starts with the offers open right now, then everything that happens to this rider (`type`: offer |
    offer_expired | offer_withdrawn | assigned | order_cancelled | order_taken_back). A sixth stream of the same
    rider closes the oldest, whose last event is `closed`; with the reason `restarting`, open it again in a moment, and
    with `token_expired`, log in again first."""
    ensure_self(principal, rider_id)
    if await session.get(Rider, rider_id) is None:
        raise NotFound("Rider not found", code="RIDER_NOT_FOUND")
    if last_event_id == THE_END:
        return Response(status_code=204)
    await session.close()  # do not hold a database connection for the life of the stream
    await get_redis().ping()  # no events without it: a clean 503 now, and not a stream that stays silent
    channel = keys.rider_channel(rider_id)
    redis = get_redis()

    async def stream():
        queue = hub.subscribe(channel, principal.id)  # first listen, then read what is open, so no offer falls in between
        said_alive = time.monotonic()
        try:  # from here on, whenever the rider leaves, the stream is forgotten again
            await hub.claim(redis, channel, principal.id, queue)
            open_now = await offers.list_offers(rider_id)
            told = {offer["offer_id"] for offer in open_now}
            yield "retry: 3000\n\n"
            yield sse_event({"type": "connected", "rider_id": str(rider_id), "offers": open_now})
            while not await request.is_disconnected():
                if principal.expired:
                    yield TOKEN_EXPIRED
                    return
                if time.monotonic() - said_alive > ALIVE_EVERY_SECONDS:
                    await hub.still_open(redis, principal.id, queue)
                    said_alive = time.monotonic()
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=ALIVE_EVERY_SECONDS)
                except TimeoutError:
                    # Quiet for a while. Pub/sub promises nothing, so look whether an offer went past us: half its time is left.
                    yield ": keep-alive\n\n"
                    try:
                        missed = [offer for offer in await offers.list_offers(rider_id) if offer["offer_id"] not in told]
                    except Exception as exc:  # the database is away: the stream goes on, and looks again next time
                        log.warning("could not look for missed offers: %s: %s", type(exc).__name__, exc)
                        continue
                    for offer in missed:
                        told.add(offer["offer_id"])
                        yield sse_event({"type": "offer", **offer}, event_id())
                    continue
                if data is None:
                    yield hub.last_event
                    return
                event = json.loads(data)
                if event["type"] == "offer":
                    if event["offer_id"] in told:
                        continue
                    told.add(event["offer_id"])
                yield sse_event(data, event_id())
        finally:
            hub.release(redis, channel, principal.id, queue)

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )
