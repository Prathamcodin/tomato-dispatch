"""Order use cases: create (idempotent), read, list, change status."""

import hashlib
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from decimal import Decimal

from redis.asyncio import Redis
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import keys
from app.core.errors import BadRequest, Conflict, Forbidden, NotFound
from app.core.redis import get_redis
from app.core.security import Principal
from app.core.time import utcnow
from app.dispatch import queue
from app.models import Customer, IdempotencyKey, Offer, Order, OrderEvent, Restaurant, Rider
from app.orders import state_machine
from app.schemas import OrderCreate
from app.tracking.eta import compute_eta, promised_seconds
from app.tracking.state import (
    get_rider_location,
    order_state,
    public_rider,
    publish_order_event,
    publish_rider_event,
    save_order_state,
)

log = logging.getLogger("tomato.orders")

AfterCommit = Callable[[], Awaitable[None]]


# ---------- views ----------


async def order_view(order: Order, redis: Redis | None = None) -> dict:
    redis = redis or get_redis()
    rider = await get_rider_location(redis, order.rider_id) if order.rider_id else None
    eta = compute_eta(order_state(order), rider, time.time())
    shown = public_rider(rider) if rider else ({"id": str(order.rider_id)} if order.rider_id else None)
    return {
        "id": str(order.id),
        "status": order.status,
        "total": float(order.total),
        "currency": order.currency,
        "payment_status": order.payment_status,
        "customer_id": str(order.customer_id),
        "restaurant_id": str(order.restaurant_id),
        "rider_id": str(order.rider_id) if order.rider_id else None,
        "items": order.items or [],
        "pickup": {"lat": order.pickup_lat, "lng": order.pickup_lng},
        "dropoff": {"lat": order.dropoff_lat, "lng": order.dropoff_lng},
        "prep_minutes": order.prep_minutes,
        "notes": order.notes,
        "created_at": order.created_at,
        "updated_at": order.updated_at,
        "promised_at": order.promised_at,
        "paid_at": order.paid_at,
        "accepted_at": order.accepted_at,
        "ready_at": order.ready_at,
        "assigned_at": order.assigned_at,
        "picked_up_at": order.picked_up_at,
        "delivered_at": order.delivered_at,
        "cancelled_at": order.cancelled_at,
        "cancel_reason": order.cancel_reason,
        "rider": shown,
        "eta": eta.as_dict() if eta else None,
        "eta_seconds": eta.seconds if eta else None,
        "eta_minutes": eta.minutes if eta else None,
        "tracking_url": f"/api/orders/{order.id}/track",
    }


async def can_view(session: AsyncSession, principal: Principal, order: Order) -> bool:
    if state_machine.is_party(principal, order):
        return True
    if principal.role == "rider":  # a rider who is being offered the order may look at it
        offered = await session.scalar(
            select(Offer.id).where(Offer.order_id == order.id, Offer.rider_id == principal.id).limit(1)
        )
        return offered is not None
    return False


async def get_order_for(session: AsyncSession, principal: Principal, order_id: uuid.UUID) -> Order:
    order = await session.get(Order, order_id)
    if order is None:
        raise NotFound("Order not found", code="ORDER_NOT_FOUND")
    if not await can_view(session, principal, order):
        raise Forbidden("This order does not belong to you", code="NOT_YOUR_ORDER")
    return order


# ---------- create ----------


def _request_hash(payload: OrderCreate) -> str:
    canonical = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _items_and_total(payload: OrderCreate) -> tuple[list[dict], Decimal]:
    items = [
        {
            "name": item.name,
            "price": float(item.price),
            "quantity": item.quantity,
            **({"menu_item_id": item.menu_item_id} if item.menu_item_id else {}),
        }
        for item in payload.items
    ]
    subtotal = sum((item.price * item.quantity for item in payload.items), Decimal("0"))
    if subtotal == 0 and payload.total is not None:
        subtotal = payload.total
    return items, subtotal.quantize(Decimal("0.01"))


async def create_order(
    session: AsyncSession, principal: Principal, payload: OrderCreate, idempotency_key: str | None
) -> tuple[Order, int, bool]:
    """Returns (order, http_status, replayed)."""
    if principal.role == "admin":
        if payload.customer_id is None:
            raise BadRequest("Admins must pass customer_id", code="CUSTOMER_REQUIRED")
        customer_id = payload.customer_id
    elif principal.role == "customer":
        customer_id = principal.id
    else:
        raise Forbidden("Only customers can place orders", code="FORBIDDEN_ROLE")

    key = (idempotency_key or "").strip() or None
    if key and len(key) > 255:
        raise BadRequest("Idempotency-Key must be at most 255 characters", code="INVALID_IDEMPOTENCY_KEY")
    request_hash = _request_hash(payload)

    async def replay() -> tuple[Order, int, bool]:
        async with session.begin():
            record = await session.get(IdempotencyKey, (principal.id, key))
            if record is None:  # the winning request rolled back; extremely rare
                raise Conflict("A request with this Idempotency-Key is still in progress", code="IDEMPOTENCY_IN_PROGRESS")
            if record.request_hash != request_hash:
                raise Conflict(
                    "This Idempotency-Key was already used with a different request body",
                    code="IDEMPOTENCY_KEY_REUSED",
                )
            order = await session.get(Order, record.order_id)
            assert order is not None
            return order, record.response_status, True

    if key:
        existing = await session.get(IdempotencyKey, (principal.id, key))
        await session.rollback()
        if existing is not None:
            return await replay()

    try:
        async with session.begin():
            customer = await session.get(Customer, customer_id)
            if customer is None:
                raise NotFound("Customer not found", code="CUSTOMER_NOT_FOUND")
            restaurant = await session.get(Restaurant, payload.restaurant_id)
            if restaurant is None:
                raise NotFound("Restaurant not found", code="RESTAURANT_NOT_FOUND")

            if payload.delivery is not None:
                drop_lat, drop_lng = payload.delivery.lat, payload.delivery.lng
            elif payload.delivery_lat is not None and payload.delivery_lng is not None:
                drop_lat, drop_lng = payload.delivery_lat, payload.delivery_lng
            elif customer.lat is not None and customer.lng is not None:
                drop_lat, drop_lng = customer.lat, customer.lng
            else:
                raise BadRequest("A delivery location is required", code="DELIVERY_LOCATION_REQUIRED")

            items, total = _items_and_total(payload)
            now = utcnow()
            eta_promise = promised_seconds(
                (restaurant.lat, restaurant.lng), (drop_lat, drop_lng), restaurant.prep_minutes
            )
            order = Order(
                id=uuid.uuid4(),
                customer_id=customer_id,
                restaurant_id=restaurant.id,
                status="PLACED",
                payment_status="PENDING",
                items=items,
                total=total,
                pickup_lat=restaurant.lat,
                pickup_lng=restaurant.lng,
                dropoff_lat=drop_lat,
                dropoff_lng=drop_lng,
                prep_minutes=restaurant.prep_minutes,
                notes=payload.notes,
                created_at=now,
                updated_at=now,
                promised_at=now + timedelta(seconds=eta_promise),
                version=1,
            )
            session.add(order)
            await session.flush()
            if key:
                session.add(
                    IdempotencyKey(user_id=principal.id, key=key, request_hash=request_hash, order_id=order.id, response_status=201)
                )
            session.add(
                OrderEvent(
                    order_id=order.id,
                    type="order_placed",
                    to_status="PLACED",
                    actor_role=principal.role,
                    actor_id=principal.id,
                    data={"total": float(total), "items": len(items)},
                )
            )
            await session.flush()
    except IntegrityError:
        # Another request with the same Idempotency-Key committed first. Return its order.
        await session.rollback()
        if key:
            return await replay()
        raise

    redis = get_redis()
    await save_order_state(redis, order)
    await publish_order_event(redis, order.id, "status", extra={"event": "order_placed"})
    return order, 201, False


# ---------- status changes ----------


async def apply_transition(
    session: AsyncSession,
    order: Order,
    target: str,
    *,
    actor_role: str,
    actor_id: uuid.UUID | None,
    reason: str | None = None,
) -> list[AfterCommit]:
    """Apply a validated transition inside the caller's transaction. Returns after-commit work."""
    redis = get_redis()
    previous = order.status
    now = utcnow()
    order.status = target
    order.version += 1
    order.updated_at = now
    if target == "ACCEPTED":
        order.accepted_at = now
    elif target == "READY":
        order.ready_at = now
    elif target == "PICKED_UP":
        order.picked_up_at = now
    elif target == "DELIVERED":
        order.delivered_at = now
    elif target == "CANCELLED":
        order.cancelled_at = now
        order.cancel_reason = reason
        order.cancelled_by = actor_role

    session.add(
        OrderEvent(
            order_id=order.id,
            type="status_changed",
            from_status=previous,
            to_status=target,
            actor_role=actor_role,
            actor_id=actor_id,
            data={"reason": reason} if reason else {},
        )
    )

    after: list[AfterCommit] = []
    rider_id = order.rider_id
    if target in state_machine.TERMINAL and rider_id is not None:
        await session.execute(
            update(Rider).where(Rider.id == rider_id, Rider.active_orders > 0).values(active_orders=Rider.active_orders - 1)
        )

        async def release_rider() -> None:
            await redis.srem(keys.rider_orders(rider_id), str(order.id))
            if target == "CANCELLED":
                await publish_rider_event(redis, rider_id, {"type": "order_cancelled", "order_id": str(order.id)})

        after.append(release_rider)
    if target == "CANCELLED":
        await session.execute(
            update(Offer)
            .where(Offer.order_id == order.id, Offer.status == "PENDING")
            .values(status="CANCELLED", responded_at=now, close_reason="order_cancelled")
        )
    if target == "READY":

        async def start_dispatch() -> None:
            await queue.enqueue(redis, order.id, "ready")

        after.append(start_dispatch)

    async def broadcast() -> None:
        state = await save_order_state(redis, order)
        await publish_order_event(redis, order.id, "status", state=state, extra={"previous_status": previous})

    after.insert(0, broadcast)
    return after


async def change_status(
    session: AsyncSession, principal: Principal, order_id: uuid.UUID, target: str, reason: str | None
) -> tuple[Order, bool]:
    after: list[AfterCommit] = []
    async with session.begin():
        order = (
            await session.execute(
                select(Order).where(Order.id == order_id).with_for_update(key_share=True).execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if order is None:
            raise NotFound("Order not found", code="ORDER_NOT_FOUND")
        if not await can_view(session, principal, order):
            raise Forbidden("This order does not belong to you", code="NOT_YOUR_ORDER")
        changed = state_machine.validate(principal, order, target)
        if changed:
            after = await apply_transition(
                session, order, target, actor_role=principal.role, actor_id=principal.id, reason=reason
            )
    for task in after:
        try:
            await task()
        except Exception:
            log.warning("after-commit task failed for order %s", order_id, exc_info=True)
    return order, changed


# ---------- lists and timeline ----------


async def list_orders(session: AsyncSession, principal: Principal, status: str | None, limit: int) -> list[Order]:
    query = select(Order).order_by(Order.created_at.desc()).limit(limit)
    if principal.role == "customer":
        query = query.where(Order.customer_id == principal.id)
    elif principal.role == "restaurant":
        query = query.where(Order.restaurant_id == principal.id)
    elif principal.role == "rider":
        query = query.where(Order.rider_id == principal.id)
    if status:
        query = query.where(Order.status == status)
    return list((await session.scalars(query)).all())


async def timeline(session: AsyncSession, order_id: uuid.UUID) -> list[OrderEvent]:
    rows = await session.scalars(
        select(OrderEvent).where(OrderEvent.order_id == order_id).order_by(OrderEvent.created_at, OrderEvent.id)
    )
    return list(rows.all())
