"""Payment webhook processing.

Order of checks:
1. Signature and freshness (signature.verify): forged and old replayed requests stop here.
2. Idempotency: the event id is inserted with ON CONFLICT DO NOTHING in the same transaction
   that updates the order, so an event takes effect exactly once, even if two copies arrive
   at the same moment.
   - Same event id, byte-identical delivery (same t and v1): a replay of a captured request,
     rejected with REPLAYED_WEBHOOK.
   - Same event id, new signature (a genuine provider retry): acknowledged with 200,
     "duplicate": true, and nothing changes.
3. payment.succeeded marks the order PAID if the amount covers the total. Only then can the
   restaurant accept it (or, for restaurants with auto-accept on, it is accepted right away).
"""

import json
import logging
import uuid
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import BadRequest, NotFound
from app.core.redis import get_redis
from app.core.time import utcnow
from app.models import Order, OrderEvent, PaymentEvent, Restaurant
from app.orders.service import AfterCommit, apply_transition
from app.payments import signature
from app.tracking.state import publish_order_event, save_order_state

log = logging.getLogger("tomato.payments")

HANDLED = {"payment.succeeded", "payment.failed"}


def _parse_amount(raw: object) -> Decimal | None:
    if raw is None:
        return None
    try:
        amount = Decimal(str(raw))
    except (InvalidOperation, ValueError) as exc:
        raise BadRequest("data.amount must be a number", code="INVALID_PAYLOAD") from exc
    if amount < 0 or not amount.is_finite():
        raise BadRequest("data.amount must be a non-negative number", code="INVALID_PAYLOAD")
    return amount.quantize(Decimal("0.01"))


async def process_webhook(session: AsyncSession, raw_body: bytes, signature_header: str | None) -> dict:
    signed_at = signature.verify(settings.webhook_secret, signature_header, raw_body, settings.webhook_tolerance_seconds)
    try:
        event = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise BadRequest("Body is not valid JSON", code="INVALID_PAYLOAD") from exc
    if not isinstance(event, dict) or not event.get("id") or not event.get("type"):
        raise BadRequest("Event needs an id and a type", code="INVALID_PAYLOAD")

    event_id = str(event["id"])[:255]
    event_type = str(event["type"])
    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    delivery_signature = (signature_header or "").strip()[:512]
    after: list[AfterCommit] = []

    async with session.begin():
        inserted = await session.execute(
            pg_insert(PaymentEvent)
            .values(id=event_id, type=event_type, signature=delivery_signature, signed_at=signed_at, outcome="received", received_at=utcnow())
            .on_conflict_do_nothing(index_elements=["id"])
            .returning(PaymentEvent.id)
        )
        if inserted.first() is None:
            existing = await session.get(PaymentEvent, event_id)
            assert existing is not None
            if existing.signature == delivery_signature:
                raise BadRequest(
                    "This exact webhook delivery was already received; replays are rejected",
                    code="REPLAYED_WEBHOOK",
                    details={"event_id": event_id},
                )
            order = await session.get(Order, existing.order_id) if existing.order_id else None
            return {
                "received": True,
                "event_id": event_id,
                "outcome": existing.outcome,
                "duplicate": True,
                "order_id": str(existing.order_id) if existing.order_id else None,
                "order_status": order.status if order else None,
                "payment_status": order.payment_status if order else None,
            }

        record = await session.get(PaymentEvent, event_id)
        assert record is not None
        if event_type not in HANDLED:
            record.outcome = "ignored"
            return {"received": True, "event_id": event_id, "outcome": "ignored"}

        try:
            order_id = uuid.UUID(str(data.get("order_id")))
        except ValueError as exc:
            raise BadRequest("data.order_id must be an order id", code="INVALID_PAYLOAD") from exc
        amount = _parse_amount(data.get("amount"))

        order = (
            await session.execute(
                select(Order).where(Order.id == order_id).with_for_update(key_share=True).execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if order is None:
            raise NotFound("No order with that id", code="ORDER_NOT_FOUND")  # rolls back, so a later retry can succeed
        record.order_id = order.id
        record.amount = amount

        if event_type == "payment.succeeded":
            if order.status == "CANCELLED":
                order.payment_status = "REFUND_DUE"
                outcome = "refund_due"
            elif order.payment_status == "PAID":
                outcome = "already_paid"
            elif amount is not None and amount + Decimal("0.01") < order.total:
                order.payment_status = "UNDERPAID"
                outcome = "underpaid"
            else:
                order.payment_status = "PAID"
                order.paid_at = utcnow()
                outcome = "paid"
                restaurant = await session.get(Restaurant, order.restaurant_id)
                if restaurant is not None and restaurant.auto_accept and order.status == "PLACED":
                    after = await apply_transition(
                        session, order, "ACCEPTED", actor_role="system", actor_id=None, reason="auto-accepted after payment"
                    )
                    outcome = "paid_and_accepted"
        else:  # payment.failed
            if order.payment_status == "PAID":
                outcome = "ignored_already_paid"
            else:
                order.payment_status = "FAILED"
                outcome = "failed"

        order.version += 1
        order.updated_at = utcnow()
        record.outcome = outcome
        session.add(
            OrderEvent(
                order_id=order.id,
                type="payment",
                actor_role="payments",
                data={"event_id": event_id, "event_type": event_type, "amount": float(amount) if amount is not None else None, "outcome": outcome},
            )
        )

    redis = get_redis()
    for task in after:
        try:
            await task()
        except Exception:
            log.warning("after-commit task failed", exc_info=True)
    if not after:
        state = await save_order_state(redis, order)
        await publish_order_event(redis, order.id, "status", state=state, extra={"payment_status": order.payment_status})
    return {
        "received": True,
        "event_id": event_id,
        "outcome": outcome,
        "duplicate": False,
        "order_id": str(order.id),
        "order_status": order.status,
        "payment_status": order.payment_status,
    }
