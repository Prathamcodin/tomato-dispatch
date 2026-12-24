import asyncio
import json
import time
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import StreamingResponse
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import keys
from app.core.config import settings
from app.core.db import get_read_session, get_session
from app.core.errors import BadRequest, Forbidden, Unprocessable
from app.core.ratelimit import rate_limit
from app.core.redis import get_redis
from app.core.security import Principal, current_principal, current_principal_stream, require_roles
from app.dispatch.explain import explain
from app.models import ORDER_STATUSES
from app.orders import service, state_machine
from app.schemas import ErrorResponse, OrderCreate, OrderList, OrderOut, SearchOut, StatusChange, TimelineOut, normalize_status
from app.tracking.hub import ALIVE_EVERY_SECONDS, THE_END, TOKEN_EXPIRED, LastEventId, event_id, hub, sse_event
from app.tracking.state import current_order_state, followed_rider, load_order_state, order_state, tracking_payload

router = APIRouter(prefix="/api/orders", tags=["Orders"])

ERRORS = {
    401: {"model": ErrorResponse, "description": "Missing or invalid token"},
    403: {"model": ErrorResponse, "description": "Not allowed"},
    404: {"model": ErrorResponse, "description": "Not found"},
}


@router.post(
    "",
    status_code=201,
    response_model=OrderOut,
    summary="Place an order (needs an Idempotency-Key header)",
    responses={
        400: {"model": ErrorResponse, "description": "IDEMPOTENCY_KEY_REQUIRED"},
        **ERRORS,
        409: {"model": ErrorResponse, "description": "Idempotency-Key reused with a different body"},
    },
)
async def create_order(
    payload: OrderCreate,
    response: Response,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", max_length=255, description="Any value of your own, new for each order")
    ] = None,
    principal: Principal = Depends(require_roles("customer", "admin")),
    session: AsyncSession = Depends(get_session),
    _: None = Depends(rate_limit("orders", capacity=300, per_minute=1200)),
) -> dict:
    """Sending the same Idempotency-Key again returns the same order (header `Idempotent-Replayed: true`),
    even when both requests arrive at the same moment. Without a key a retry could order twice, so it is required. The server
    works out the total; if the restaurant has published a menu, only the menu's prices count."""
    if not idempotency_key or not idempotency_key.strip():
        raise BadRequest("Send an Idempotency-Key header: any value of your own, new for each order", code="IDEMPOTENCY_KEY_REQUIRED")
    order, status_code, replayed = await service.create_order(session, principal, payload, idempotency_key)
    response.status_code = status_code
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    response.headers["Location"] = f"/api/orders/{order.id}"
    return await service.order_view(order, principal)


@router.get("", response_model=OrderList, summary="List my orders (admins see all)")
async def list_orders(
    status: str | None = Query(default=None, description=f"One of {', '.join(ORDER_STATUSES)}"),
    refund_due: bool = Query(default=False, description="Only orders with money to give back"),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0, le=100_000, description="Skip so many: `next_offset` of the page before"),
    restaurant_id: uuid.UUID | None = Query(default=None, description="Only this restaurant's"),
    customer_id: uuid.UUID | None = Query(default=None, description="Only this customer's"),
    principal: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    try:
        wanted = normalize_status(status) if status else None
    except ValueError as exc:
        raise Unprocessable(str(exc), details=[{"field": "status", "message": str(exc)}]) from exc
    found = await service.list_orders(
        session, principal, wanted, limit + 1, refund_due=refund_due, offset=offset, restaurant_id=restaurant_id, customer_id=customer_id
    )
    return {"orders": await service.order_views(found[:limit], principal), "next_offset": offset + limit if len(found) > limit else None}


@router.get("/{order_id}", response_model=OrderOut, summary="Get one order", responses=ERRORS)
async def get_order(
    order_id: uuid.UUID,
    principal: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    """For the order's customer, restaurant and current rider, and for admins. The rider's position is shown while they
    are working on the order. A rider with an open offer sees the job, but not whose order it is, and one who has
    finished it no longer sees the customer's address."""
    order = await service.get_order_for(session, principal, order_id, or_offered=True)
    return await service.order_view(order, principal)


@router.post(
    "/{order_id}/status",
    response_model=OrderOut,
    summary="Move an order to its next status",
    responses={**ERRORS, 409: {"model": ErrorResponse, "description": "Illegal transition, or payment / rider missing"}},
)
async def change_status(
    order_id: uuid.UUID,
    body: StatusChange,
    principal: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Legal moves: PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED, plus CANCELLED by the rules in the README.
    Restaurants accept (only after payment) and mark READY; the assigned rider marks PICKED_UP and DELIVERED."""
    order, _changed = await service.change_status(session, principal, order_id, body.status, body.reason)
    return await service.order_view(order, principal)


@router.get("/{order_id}/events", response_model=TimelineOut, summary="The order's full timeline", responses=ERRORS)
async def order_timeline(
    order_id: uuid.UUID,
    principal: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    """What happened to the order, oldest first. Admins see every detail; the order's own people see what happened, but
    not who else was asked about it, from how far, or which other order rode along: that is other people's business."""
    order = await service.get_order_for(session, principal, order_id)
    if not state_machine.is_party(principal, order):  # a rider who is only being asked sees the job, not its history
        raise Forbidden("Only the people on this order can see its history", code="NOT_YOUR_ORDER")
    events = await service.timeline(session, order_id)
    return {
        "order_id": str(order_id),
        "events": [
            {
                "type": e.type,
                "from_status": e.from_status,
                "to_status": e.to_status,
                "actor_role": e.actor_role,
                "data": e.data or {} if principal.is_admin else shown_to_parties(e.data or {}),
                "created_at": e.created_at,
            }
            for e in events
        ],
    }


@router.get("/{order_id}/dispatch", response_model=SearchOut, summary="Why this rider? The search, step by step", responses=ERRORS)
async def search_for_a_rider(
    order_id: uuid.UUID,
    principal: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    """Who was asked, why them and not somebody nearer, and what they answered. For ops, because it says where other riders
    were. In a test run the riders are made up, so there everybody who belongs to the order may read it."""
    order = await service.get_order_for(session, principal, order_id)
    if not principal.is_admin and not (settings.eval_mode and order.fleet):
        raise Forbidden("Only ops can see who was asked and why", code="FORBIDDEN_ROLE")
    return {"order_id": str(order_id), **explain(await service.timeline(session, order_id))}


# What an order's own people may read in its events. Anything else (which riders were asked, their distances and loads,
# the order an offer was batched with) is left out: a list of what may be shown cannot leak a field added later.
SHOWN_TO_PARTIES = {"offer_id", "reason", "attempt", "batched", "total", "items", "amount", "outcome", "event_type", "refund_due", "dispatch"}


def shown_to_parties(data: dict) -> dict:
    shown = {key: value for key, value in data.items() if key in SHOWN_TO_PARTIES}
    if isinstance(data.get("surge"), dict):
        shown["surge"] = {"level": data["surge"].get("level")}
    return shown


HEARTBEAT_SECONDS = 15


@router.get(
    "/{order_id}/track",
    summary="Live tracking stream (Server-Sent Events)",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {"text/event-stream": {}},
            "description": "Each event is `data: {json}` with type snapshot | status | assigned | location | eta | "
            "rider_offline | dispatch | closed, the order status, the rider's position and the ETA.",
        },
        204: {"description": "Nothing more to come: you have seen the last event of this stream (`Last-Event-ID: end`)"},
        **ERRORS,
    },
)
async def track_order(
    order_id: uuid.UUID,
    request: Request,
    principal: Principal = Depends(current_principal_stream),
    session: AsyncSession = Depends(get_read_session),
    _: None = Depends(rate_limit("streams", capacity=300, per_minute=600)),
    last_event_id: LastEventId = None,
) -> Response:
    """Open with `Authorization: Bearer <token>` or `?token=<token>` (for browser EventSource).
    The first event is a full snapshot; then a `location` event arrives with every rider ping (about every 5 s),
    each carrying a fresh ETA, plus `status` events on every change. When nothing else happens, for example while the
    food is cooking, an `eta` event comes every 15 s. `rider_offline` says that the rider's phone has been silent for a
    minute; the next `location` event means it is back. The stream ends after DELIVERED or CANCELLED.
    One person can follow the same order on five screens: a sixth closes the oldest, whose last event is `closed`. With the
    reason `restarting` it means: open the stream again in a moment (browsers do that by themselves), and with
    `token_expired`: log in again first."""
    order = await service.get_order_for(session, principal, order_id)
    if last_event_id == THE_END:
        return Response(status_code=204)
    state = order_state(order)
    await session.close()  # do not hold a database connection for the life of the stream

    redis = get_redis()
    await redis.ping()  # nothing to follow without it: a clean 503 now, and not a stream that breaks at once
    channel = keys.order_channel(order_id)

    def theirs(rider_id: str | None) -> bool:
        """A rider may follow an order only while it is theirs; everybody else here stays a party for good."""
        return principal.role != "rider" or rider_id == str(principal.id)

    async def stream():
        nonlocal state
        queue = hub.subscribe(channel, principal.id)
        said_alive = time.monotonic()
        try:  # from here on, whenever the customer leaves, the stream is forgotten again
            await hub.claim(redis, channel, principal.id, queue)
            yield "retry: 3000\n\n"
            # Look again now that we are listening, so a change made since the first read is not missed.
            latest = await load_order_state(redis, order_id)
            if latest and latest["v"] > state["v"]:
                state = latest
            while theirs(state["rider_id"]):
                over = state["status"] in state_machine.TERMINAL
                yield sse_event(tracking_payload("snapshot", state, await followed_rider(redis, state)), event_id(last=over))
                if over:
                    return
                seen = state["v"]
                state = None
                while state is None:
                    if await request.is_disconnected():
                        return
                    if principal.expired:
                        yield TOKEN_EXPIRED
                        return
                    try:
                        data = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
                    except TimeoutError:
                        # Quiet for a while. Pub/sub promises nothing, so check that no change went past us: a newer
                        # version starts over with a snapshot (which ends the stream if the order is finished). If
                        # nothing changed, the time has: send a fresh ETA, so that it also counts down while cooking.
                        try:
                            await hub.still_open(redis, principal.id, queue)
                            said_alive = time.monotonic()
                            latest = await current_order_state(redis, order_id)
                            if latest and latest["v"] > seen:
                                state = latest
                            elif latest:
                                yield sse_event(tracking_payload("eta", latest, await followed_rider(redis, latest)), event_id())
                        except (RedisError, SQLAlchemyError, OSError):
                            yield ": keep-alive\n\n"
                        continue
                    if data is None:
                        yield hub.last_event
                        return
                    if time.monotonic() - said_alive > ALIVE_EVERY_SECONDS:  # a busy stream says so as well
                        await hub.still_open(redis, principal.id, queue)
                        said_alive = time.monotonic()
                    event = json.loads(data)
                    if event["version"] < seen:  # overtaken by a newer one
                        continue
                    if not theirs(event["rider_id"]):
                        return
                    seen = event["version"]
                    over = event["status"] in state_machine.TERMINAL
                    yield sse_event(data, event_id(last=over))
                    if over:
                        return
        finally:
            hub.release(redis, channel, principal.id, queue)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )
