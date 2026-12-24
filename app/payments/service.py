"""Payment webhook processing.

Order of checks:
1. Signature and freshness (signature.verify): forged and old replayed requests stop here.
2. Idempotency: the event id is inserted with ON CONFLICT DO NOTHING in the same transaction
   that updates the order, so an event takes effect exactly once, even if two copies arrive
   at the same moment. The answer to a later copy depends on its signature, which covers the time:
   - signed again, it is the provider, who never got our answer: 200 with "duplicate": true. An
     error would make them try again for ever.
   - the very same signature is a replay, somebody sending what they have recorded: 409. Should it
     be the provider after all, whose HTTP library sent the same bytes again, the answer says that
     we have the payment ("duplicate": true, as in the 200), so they can stop too.
   Neither changes anything. What broke off before the commit left nothing behind, so the same
   bytes are a new event then. The same id on a different payment is no copy at all: it gets a 409
   too, because calling it a duplicate would lose that payment without a word.
3. payment.succeeded marks the order PAID once everything paid so far covers the total. Only then
   can the restaurant accept it (or, for restaurants with auto-accept on, it is accepted right away).
4. Every payment is added to the order's amount_paid, so money that is too much is never lost sight
   of: a second payment, a larger one, or one for a cancelled order all show up as refund_due.
"""

import json
import logging
import uuid
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.after import Step, run_after_commit
from app.core.config import settings
from app.core.errors import BadRequest, Conflict, NotFound
from app.core.redis import get_redis
from app.core.time import utcnow
from app.models import Order, OrderEvent, PaymentEvent, Restaurant
from app.orders.service import apply_transition
from app.payments import signature
from app.tracking.state import order_state, publish_order_event, save_order_state

log = logging.getLogger("tomato.payments")

HANDLED = {"payment.succeeded", "payment.failed"}
MAX_AMOUNT = Decimal("9999999999.99")  # what the column holds


def _invalid(message: str) -> BadRequest:
    return BadRequest(message, code="INVALID_PAYLOAD")


def _parse_amount(raw: object) -> Decimal:
    try:
        amount = Decimal(str(raw))
    except InvalidOperation as exc:
        raise _invalid("data.amount must be a number") from exc
    if isinstance(raw, bool) or not amount.is_finite() or not 0 <= amount <= MAX_AMOUNT:
        raise _invalid(f"data.amount must be between 0 and {MAX_AMOUNT}")
    cents = amount.quantize(Decimal("0.01"))
    if cents != amount:  # never round: 99.999 is less than 100
        raise _invalid("data.amount can have at most two decimal places")
    return cents


def _parse_event(raw_body: bytes) -> tuple[str, str, dict]:
    try:
        event = json.loads(raw_body, parse_float=Decimal)  # a float would already have rounded the amount
    except (ValueError, InvalidOperation, RecursionError) as exc:  # the last one: thousands of nested brackets
        raise _invalid("Body is not valid JSON") from exc
    if not isinstance(event, dict):
        raise _invalid("Body must be a JSON object")
    event_id, event_type = str(event.get("id") or ""), str(event.get("type") or "")
    for name, value, longest in (("id", event_id, 255), ("type", event_type, 64)):
        if not value or len(value) > longest or not value.isprintable():
            raise _invalid(f"The event needs a {name} of at most {longest} printable characters")
    data = event.get("data")
    return event_id, event_type, data if isinstance(data, dict) else {}


def _parse_payment(event_type: str, data: dict) -> tuple[uuid.UUID, Decimal | None]:
    try:
        order_id = uuid.UUID(str(data.get("order_id")))
    except ValueError as exc:
        raise _invalid("data.order_id must be an order id") from exc
    if data.get("amount") is not None:
        return order_id, _parse_amount(data["amount"])
    if event_type == "payment.succeeded":
        raise _invalid("data.amount is required: we never assume how much was paid")
    return order_id, None


async def process_webhook(session: AsyncSession, raw_body: bytes, signature_header: str | None) -> dict:
    signed_at = signature.verify(settings.webhook_secret, signature_header, raw_body, settings.webhook_tolerance_seconds)
    event_id, event_type, data = _parse_event(raw_body)
    order_id, amount = _parse_payment(event_type, data) if event_type in HANDLED else (None, None)
    after: list[Step] = []
    signed = signature.sign(settings.webhook_secret, signed_at, raw_body)

    async with session.begin():
        inserted = await session.execute(
            pg_insert(PaymentEvent)
            .values(
                id=event_id,
                type=event_type,
                signature=signed,
                signed_at=signed_at,
                outcome="received",
                received_at=utcnow(),
            )
            .on_conflict_do_nothing(index_elements=["id"])
            .returning(PaymentEvent.id)
        )
        if inserted.first() is None:
            existing = await session.get(PaymentEvent, event_id)
            assert existing is not None
            if (existing.type, existing.order_id, existing.amount) != (event_type, order_id, amount):
                log.warning("payment event id used twice for different payments",
                            extra={"data": {"event_id": event_id, "first_order": str(existing.order_id), "order_id": str(order_id)}})
                raise Conflict("This event id was already used for a different payment", code="EVENT_ID_REUSED",
                               details={"event_id": event_id})
            if existing.signature == signed:
                log.warning("payment webhook replayed", extra={"data": {"event_id": event_id}})
                raise Conflict("This very request was processed before. The payment counts once, so there is no need to send it again",
                               code="WEBHOOK_REPLAYED", details={"event_id": event_id, "duplicate": True})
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
            assert amount is not None
            order.amount_paid += amount
            if order.status == "CANCELLED":
                order.payment_status = "REFUND_DUE"
                outcome = "refund_due"
            elif order.payment_status == "PAID":
                outcome = "already_paid"
            elif order.amount_paid < order.total:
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
        elif order.payment_status in ("PENDING", "FAILED"):  # payment.failed
            order.payment_status = "FAILED"
            outcome = "failed"
        else:  # an earlier payment went through; a failed extra attempt does not undo it
            outcome = "ignored"

        order.version += 1
        order.updated_at = utcnow()
        record.outcome = outcome
        details = {"event_id": event_id, "event_type": event_type, "amount": None if amount is None else float(amount), "outcome": outcome}
        if order.refund_due:
            details["refund_due"] = float(order.refund_due)
        session.add(
            OrderEvent(
                order_id=order.id,
                type="payment",
                actor_role="payments",
                data=details,
            )
        )

    redis = get_redis()
    if not after:
        paid = {"payment_status": order.payment_status}
        after = [
            lambda: save_order_state(redis, order),
            lambda: publish_order_event(redis, order.id, "status", state=order_state(order), extra=paid),
        ]
    await run_after_commit(f"payment {event_id}", after)
    return {
        "received": True,
        "event_id": event_id,
        "outcome": outcome,
        "duplicate": False,
        "order_id": str(order.id),
        "order_status": order.status,
        "payment_status": order.payment_status,
    }
