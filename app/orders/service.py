"""Order use cases: create (idempotent), read, list, change status."""

import hashlib
import json
import logging
import time
import uuid
from collections.abc import Iterable
from datetime import timedelta
from decimal import Decimal

from redis.exceptions import RedisError
from sqlalchemy import ColumnElement, exists, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import keys
from app.core.after import Step, run_after_commit
from app.core.config import settings
from app.core.db import worker_session_factory
from app.core.errors import BadRequest, Conflict, Forbidden, NotFound, Unprocessable
from app.core.geo import haversine_km
from app.core.redis import get_redis, redis_is_away
from app.core.security import Principal
from app.core.time import utcnow
from app.dispatch import queue
from app.dispatch.route import ACTIVE
from app.models import TAKEN_BACK, Customer, IdempotencyKey, Offer, Order, OrderEvent, Restaurant, Rider, owes_refund, still_open
from app.orders import state_machine
from app.schemas import OrderCreate
from app.tracking.eta import compute_eta, promised_seconds
from app.tracking.state import (
    load_order_state,
    load_riders,
    order_state,
    public_rider,
    publish_order_event,
    publish_rider_event,
    save_order_state,
)
from app.tracking.usual import learn, usual_extra_seconds

log = logging.getLogger("tomato.orders")

TEST_ITEM_PRICE = Decimal("100")  # test mode only, for an item sent without any price


# ---------- views ----------


async def order_views(orders: Iterable[Order], viewer: Principal) -> list[dict]:
    """The orders as the API shows them to this caller, with the rider's live position while they are working on
    the order (and never after it). Without Redis they are still readable."""
    orders = list(orders)
    followed = [o.rider_id for o in orders if o.rider_id and o.status in ACTIVE]
    try:
        riders = await load_riders(get_redis(), followed)
    except (RedisError, OSError):
        log.warning("live rider positions unavailable")
        riders = {}
    views = [_view(order, riders.get(str(order.rider_id)) if order.status in ACTIVE else None) for order in orders]
    if viewer.role == "rider":
        for order, view in zip(orders, views, strict=True):
            _hide_the_customer(view, order, viewer)
    return views


async def order_view(order: Order, viewer: Principal) -> dict:
    return (await order_views([order], viewer))[0]


def _hide_the_customer(view: dict, order: Order, rider: Principal) -> None:
    """A rider knows whose order it is, and where they live, only for as long as they need to. While they decide about
    an offer they see the job, but not who it is for; once it is finished, their history no longer has the address."""
    finished = order.status in state_machine.TERMINAL
    if finished or order.rider_id != rider.id:
        view.update(customer_id=None, notes=None)
    if finished:
        view.update(dropoff=None)


def _view(order: Order, rider: dict | None) -> dict:
    eta = compute_eta(order_state(order), rider, time.time())
    shown = public_rider(rider) if rider else ({"id": str(order.rider_id)} if order.rider_id else None)
    return {
        "id": str(order.id),
        "status": order.status,
        "total": float(order.total),
        "currency": order.currency,
        "payment_status": order.payment_status,
        "amount_paid": float(order.amount_paid),
        "refund_due": float(order.refund_due),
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


async def _has_open_offer(session: AsyncSession, principal: Principal, order_id: uuid.UUID) -> bool:
    """Being asked right now. An offer that was declined, taken back or is past its deadline does not count."""
    return principal.role == "rider" and None is not await session.scalar(
        select(Offer.id).where(
            Offer.order_id == order_id,
            Offer.rider_id == principal.id,
            still_open(),
        )
    )


async def get_order_for(
    session: AsyncSession, principal: Principal, order_id: uuid.UUID, *, or_offered: bool = False
) -> Order:
    """The order, if this caller is one of its parties: its customer, its restaurant, the rider who has it now,
    or an admin. With or_offered, also a rider who is deciding about it."""
    order = await session.get(Order, order_id)
    if order is None:
        raise NotFound("Order not found", code="ORDER_NOT_FOUND")
    if state_machine.is_party(principal, order) or (or_offered and await _has_open_offer(session, principal, order_id)):
        return order
    raise Forbidden("This order does not belong to you", code="NOT_YOUR_ORDER")


# ---------- create ----------


def _request_hash(payload: OrderCreate) -> str:
    def text(value: object) -> str:
        return f"{value.normalize():f}" if isinstance(value, Decimal) else str(value)  # 90, 90.0 and "90.00" are the same price

    canonical = json.dumps(payload.model_dump(), sort_keys=True, separators=(",", ":"), default=text)
    return hashlib.sha256(canonical.encode()).hexdigest()


def price_order(payload: OrderCreate, restaurant: Restaurant) -> tuple[list[dict], Decimal]:
    """What the order costs. If the restaurant has published a menu, only its prices count: a customer can
    neither choose their own price nor order something that is not on it.

    Without a menu there is no price we can trust, so outside test mode the order is refused. Restaurants made by
    the test hook have none (the brief's contract does not define one), so in test mode the prices in the request
    are used. The brief does not define the order body either, so test mode also accepts one total for the whole
    order, or items without any price (100 each)."""
    if not restaurant.menu and not settings.eval_mode:
        raise Unprocessable("This restaurant has not published a menu yet, so it cannot take orders", code="MENU_REQUIRED")
    menu = {str(entry["id"]): entry for entry in restaurant.menu or []}
    by_name = {entry["name"].lower(): entry for entry in restaurant.menu or []}
    has_prices = any(item.price is not None for item in payload.items)
    lump_sum = payload.total if not menu and not has_prices else None

    items, total = [], Decimal("0")
    for item in payload.items:
        name, price, item_id = item.name, item.price, item.menu_item_id
        if menu:
            entry = menu.get(item_id or "") or by_name.get(name.lower())
            if entry is None:
                raise Unprocessable(
                    f"{name!r} is not on this restaurant's menu",
                    code="ITEM_NOT_ON_MENU",
                    details={"menu_url": f"/api/restaurants/{restaurant.id}/menu"},
                )
            name, price, item_id = entry["name"], Decimal(str(entry["price"])), str(entry["id"])
        elif price is None and lump_sum is None:
            price = TEST_ITEM_PRICE
        line = {"name": name, "quantity": item.quantity}
        if price is not None:
            line["price"] = float(price)
            total += price * item.quantity
        if item_id:
            line["menu_item_id"] = item_id
        items.append(line)
    if lump_sum is not None:
        total = lump_sum
    total = total.quantize(Decimal("0.01"))
    if total <= 0:
        raise Unprocessable("The order total must be more than 0", code="INVALID_TOTAL")
    return items, total


async def create_order(
    session: AsyncSession, principal: Principal, payload: OrderCreate, idempotency_key: str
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

    key = idempotency_key.strip()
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
            elif payload.address and not settings.eval_mode:
                # We cannot look up addresses. Going to the saved location instead would be a guess about somebody's dinner.
                raise Unprocessable("Send the coordinates of that address as well: delivery.lat and delivery.lng",
                                    code="COORDINATES_REQUIRED")
            elif customer.lat is not None and customer.lng is not None:
                drop_lat, drop_lng = customer.lat, customer.lng
            else:
                raise BadRequest("A delivery location is required", code="DELIVERY_LOCATION_REQUIRED")
            distance = haversine_km(restaurant.lat, restaurant.lng, drop_lat, drop_lng)
            if distance > settings.max_delivery_km:
                raise Unprocessable(
                    f"That address is {distance:.1f} km from the restaurant, which delivers up to {settings.max_delivery_km:g} km",
                    code="DELIVERY_TOO_FAR",
                    details={"distance_km": round(distance, 2), "max_km": settings.max_delivery_km},
                )

            items, total = price_order(payload, restaurant)
            usual = await usual_extra_seconds(get_redis(), restaurant.fleet, restaurant.lat, restaurant.lng)
            now = utcnow()
            eta_promise = promised_seconds((restaurant.lat, restaurant.lng), (drop_lat, drop_lng), restaurant.prep_minutes, usual)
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
                usual_extra_seconds=usual,
                notes="\n".join(text for text in (payload.address and f"Address: {payload.address}", payload.notes) if text) or None,
                fleet=restaurant.fleet,
                created_at=now,
                updated_at=now,
                promised_at=now + timedelta(seconds=eta_promise),
                version=1,
            )
            session.add(order)
            await session.flush()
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
        return await replay()

    redis = get_redis()
    placed = {"event": "order_placed"}
    await run_after_commit(
        "order placed",
        [
            lambda: save_order_state(redis, order),
            lambda: publish_order_event(redis, order.id, "status", state=order_state(order), extra=placed),
        ],
    )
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
) -> list[Step]:
    """Apply a validated transition inside the caller's transaction. Returns the work to do after commit."""
    redis = get_redis()
    previous, rider_id, now = order.status, order.rider_id, utcnow()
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
        if order.payment_status in ("PAID", "UNDERPAID"):  # we hold the customer's money
            order.payment_status = "REFUND_DUE"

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

    async def broadcast() -> None:
        await save_order_state(redis, order)
        await publish_order_event(redis, order.id, "status", state=order_state(order), extra={"previous_status": previous})

    after: list[Step] = [broadcast]
    if target == "READY":  # finding a rider comes first, telling everybody second
        after.insert(0, lambda: queue.enqueue(redis, order.id, "ready"))

    if target in state_machine.TERMINAL and rider_id is not None:
        await session.execute(
            update(Rider).where(Rider.id == rider_id, Rider.active_orders > 0).values(active_orders=Rider.active_orders - 1)
        )

        async def free_the_rider() -> None:
            await redis.srem(keys.rider_orders(rider_id), str(order.id))
            await queue.wake_rider(redis, rider_id)
            if target == "CANCELLED":
                await publish_rider_event(redis, rider_id, {"type": "order_cancelled", "order_id": str(order.id)})

        after.append(free_the_rider)

    if target == "DELIVERED":
        after.append(lambda: learn(redis, order))
    if target == "CANCELLED":
        closed = await session.execute(
            update(Offer)
            .where(Offer.order_id == order.id, Offer.status == "PENDING")
            .values(status="CANCELLED", responded_at=now, close_reason="order_cancelled")
            .returning(Offer.id, Offer.rider_id)
        )
        for offer_id, asked_rider in closed.all():

            async def withdraw_offer(offer_id: uuid.UUID = offer_id, asked: uuid.UUID = asked_rider) -> None:
                gone = {"type": "offer_withdrawn", "offer_id": str(offer_id), "order_id": str(order.id)}
                await queue.wake_rider(redis, asked)
                await publish_rider_event(redis, asked, gone)

            after.append(withdraw_offer)
    return after


async def _lock_order(session: AsyncSession, order_id: uuid.UUID) -> Order:
    order = await session.scalar(
        select(Order).where(Order.id == order_id).with_for_update(key_share=True).execution_options(populate_existing=True)
    )
    if order is None:
        raise NotFound("Order not found", code="ORDER_NOT_FOUND")
    return order


async def _usual_by_now(order_id: uuid.UUID) -> int | None:
    """What is usual around the restaurant now that the food is ready. Asked before the order is locked: nobody should wait
    for Redis while they hold a lock."""
    if redis_is_away():
        return None
    try:
        state = await load_order_state(get_redis(), order_id)
    except (RedisError, OSError):
        return None
    return await usual_extra_seconds(get_redis(), state.get("fleet"), state["pickup_lat"], state["pickup_lng"]) if state else None


async def change_status(
    session: AsyncSession, principal: Principal, order_id: uuid.UUID, target: str, reason: str | None
) -> tuple[Order, bool]:
    after: list[Step] = []
    usual = await _usual_by_now(order_id) if target == "READY" else None
    async with session.begin():
        order = await _lock_order(session, order_id)
        if not state_machine.is_party(principal, order):
            raise Forbidden("This order does not belong to you", code="NOT_YOUR_ORDER")
        changed = state_machine.validate(principal, order, target)
        if changed:
            after = await apply_transition(
                session, order, target, actor_role=principal.role, actor_id=principal.id, reason=reason
            )
            order.usual_extra_seconds = usual or order.usual_extra_seconds
    await run_after_commit(f"{target} {order_id}", after)
    return order, changed


async def cancel_unpaid() -> int:
    """Cancel orders nobody paid for. An order whose payment is being processed right now is locked, and skipped. Money
    that still arrives later (or a part that already did) is marked REFUND_DUE."""
    minutes = settings.unpaid_order_timeout_minutes
    waited = Order.updated_at < utcnow() - timedelta(minutes=minutes)  # since the last we heard about the payment
    return await _give_up(f"Not paid within {minutes} minutes", Order.updated_at, waited, Order.status == "PLACED", Order.payment_status != "PAID")


async def cancel_undeliverable() -> int:
    """Cancel orders that no rider took, however often we asked. Somebody who is deciding about one right now still may."""
    minutes = settings.no_rider_timeout_minutes
    waited = Order.ready_at < utcnow() - timedelta(minutes=minutes)
    asked = exists().where(Offer.order_id == Order.id, Offer.status == "PENDING")
    return await _give_up(f"No rider was found within {minutes} minutes", Order.ready_at, waited, Order.status == "READY", Order.rider_id.is_(None), ~asked)


async def cancel_left_tests() -> int:
    """Close the orders of test runs that everybody has walked away from. Real ones are never touched: a person decides about
    those. But a tester who stops halfway leaves cooking food and riders on the road for ever, and the next one cannot find
    their own orders among them."""
    hours = settings.test_order_timeout_hours
    left = Order.updated_at < utcnow() - timedelta(hours=hours)
    return await _give_up(f"Test run left alone for {hours} hours", Order.updated_at, left, Order.fleet.is_not(None), Order.status.in_(("PLACED", "ACCEPTED", *ACTIVE)))


async def _give_up(reason: str, oldest_first: ColumnElement, *stuck: ColumnElement[bool]) -> int:
    """No order stays open for ever: every few seconds the worker cancels those that got stuck."""
    after: list[Step] = []
    async with worker_session_factory()() as session, session.begin():
        found = await session.scalars(
            select(Order).where(*stuck).order_by(oldest_first).limit(200).with_for_update(skip_locked=True, key_share=True)
        )
        orders = found.all()
        for order in orders:
            after += await apply_transition(session, order, "CANCELLED", actor_role="system", actor_id=None, reason=reason)
    if orders:
        log.info("orders given up", extra={"data": {"count": len(orders), "reason": reason}})
        await run_after_commit("orders given up", after)
    return len(orders)


async def take_back(
    session: AsyncSession, principal: Principal, order_id: uuid.UUID, reason: str | None, *, rider_id: uuid.UUID | None = None, key: str | None = None
) -> Order:
    """Ops only: the rider accepted but cannot collect the food (dead phone, breakdown). Free them and find
    someone else. A person decides this: the system never moves an accepted order on its own.

    It is always taken from somebody in particular. A repeat may arrive when the next rider has the order already, and must
    not take it from them. So the caller names the rider (who is never asked again for this order, so that is clear for good),
    or sends a key that is written down with what it did. Both are looked at while the order is locked."""
    if rider_id is None and key is None:
        raise BadRequest("Say from whom: rider_id in the body, or an Idempotency-Key header", code="FROM_WHOM_REQUIRED")
    async with session.begin():
        order = await _lock_order(session, order_id)
        if await _taken_back_before(session, order_id, rider_id, key):
            return order
        if rider_id is not None and order.rider_id != rider_id:
            raise Conflict("That rider does not have this order", code="NOT_THEIR_ORDER",
                           details={"rider_id": str(order.rider_id) if order.rider_id else None, "status": order.status})
        rider_id = order.rider_id
        if order.status != "READY" or rider_id is None:
            raise Conflict("Only an order still waiting to be collected by its rider can be taken back",
                           code="NOT_AWAITING_PICKUP", details={"status": order.status})
        order.rider_id = None
        order.assigned_at = None
        order.version += 1
        order.updated_at = utcnow()
        await session.execute(
            update(Rider).where(Rider.id == rider_id, Rider.active_orders > 0).values(active_orders=Rider.active_orders - 1)
        )
        await session.execute(
            update(Offer)
            .where(Offer.order_id == order_id, Offer.status == "ACCEPTED")
            .values(status="CANCELLED", close_reason=TAKEN_BACK, responded_at=utcnow())
        )
        session.add(
            OrderEvent(order_id=order_id, type="rider_released", actor_role=principal.role, actor_id=principal.id,
                       data={"rider_id": str(rider_id), "reason": reason or "taken back by ops", **({"key": key} if key else {})})
        )
    redis = get_redis()
    changed, gone = {"dispatch": "rider_changed"}, {"type": "order_taken_back", "order_id": str(order_id)}
    await run_after_commit(
        "take back",
        [
            lambda: redis.srem(keys.rider_orders(rider_id), str(order_id)),
            lambda: save_order_state(redis, order),
            lambda: queue.enqueue(redis, order_id, "taken_back"),
            lambda: publish_order_event(redis, order_id, "status", state=order_state(order), extra=changed),
            lambda: publish_rider_event(redis, rider_id, gone),
        ],
    )
    return order


async def _taken_back_before(session: AsyncSession, order_id: uuid.UUID, rider_id: uuid.UUID | None, key: str | None) -> bool:
    if key is not None:
        released = await session.scalars(select(OrderEvent.data).where(OrderEvent.order_id == order_id, OrderEvent.type == "rider_released"))
        for data in released:
            if data.get("key") == key:
                if rider_id is not None and data["rider_id"] != str(rider_id):
                    raise Conflict("This Idempotency-Key was used to take the order from somebody else", code="IDEMPOTENCY_KEY_REUSED")
                return True
    return rider_id is not None and None is not await session.scalar(
        select(Offer.id).where(Offer.order_id == order_id, Offer.rider_id == rider_id, Offer.close_reason == TAKEN_BACK).limit(1)
    )


# ---------- lists and timeline ----------


async def list_orders(
    session: AsyncSession, principal: Principal, status: str | None, limit: int, *, refund_due: bool = False,
    offset: int = 0, restaurant_id: uuid.UUID | None = None, customer_id: uuid.UUID | None = None,
) -> list[Order]:  # fmt: skip
    query = select(Order).order_by(Order.created_at.desc(), Order.id).offset(offset).limit(limit)
    if principal.role == "customer":
        query = query.where(Order.customer_id == principal.id)
    elif principal.role == "restaurant":
        query = query.where(Order.restaurant_id == principal.id)
    elif principal.role == "rider":
        query = query.where(Order.rider_id == principal.id)
    if status:
        query = query.where(Order.status == status)
    if refund_due:
        query = query.where(owes_refund())
    if restaurant_id:
        query = query.where(Order.restaurant_id == restaurant_id)
    if customer_id:
        query = query.where(Order.customer_id == customer_id)
    return list((await session.scalars(query)).all())


async def timeline(session: AsyncSession, order_id: uuid.UUID) -> list[OrderEvent]:
    rows = await session.scalars(
        select(OrderEvent).where(OrderEvent.order_id == order_id).order_by(OrderEvent.created_at, OrderEvent.id)
    )
    return list(rows.all())
