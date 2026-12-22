"""The tools Claude can call. They are bound, on our side, to the one order the asker is allowed
to see: the model cannot name another order, so a prompt like "show me order X" cannot leak
someone else's data. Every answer the model gives is built from these results."""

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.geo import haversine_km
from app.core.redis import get_redis
from app.core.time import iso, to_epoch
from app.models import Order, OrderEvent, Restaurant
from app.orders.state_machine import ACTORS, TERMINAL
from app.support.delays import classify, search_state
from app.support.grounding import Facts, numbers_in
from app.tracking.eta import compute_eta
from app.tracking.state import followed_rider, order_state

STATUS_MEANING = {
    "PLACED": "Order received; waiting for payment and for the restaurant to confirm.",
    "ACCEPTED": "The restaurant confirmed the order and is preparing the food.",
    "READY": "The food is ready at the restaurant; a rider is being assigned or is on the way to collect it.",
    "PICKED_UP": "The rider has collected the food and is on the way to the customer.",
    "DELIVERED": "The order has been delivered.",
    "CANCELLED": "The order was cancelled.",
}

EMPTY_SCHEMA = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}

TOOL_DEFINITIONS = [
    {
        "name": "get_order_status",
        "description": "Current status of the customer's order, what the status means, payment state, what was paid and "
        "what is due back, whether the customer can still cancel it, restaurant, items, the time of every step so far, and "
        "how long ago it was delivered.",
        "input_schema": EMPTY_SCHEMA,
        "strict": True,
    },
    {
        "name": "get_rider_location",
        "description": "Whether a rider is assigned, and if so where they are, how far they are from the "
        "restaurant and from the customer, how fast they are moving and when we last heard from them.",
        "input_schema": EMPTY_SCHEMA,
        "strict": True,
    },
    {
        "name": "get_eta",
        "description": "Estimated time until delivery right now, the delivery time promised when the order "
        "was placed, and whether the order is late.",
        "input_schema": EMPTY_SCHEMA,
        "strict": True,
    },
    {
        "name": "get_delay_analysis",
        "description": "Why the order is late or at risk of being late: reasons ranked by importance, each "
        "with the evidence behind it. Use this for questions like 'why is it late?'.",
        "input_schema": EMPTY_SCHEMA,
        "strict": True,
    },
    {
        "name": "get_dispatch_history",
        "description": "How the search for a rider went or is going: how many riders were asked, how many did not "
        "answer in time or declined, whether one is deciding right now, and how long the food has been ready. "
        "Use this for questions like 'why has no rider accepted?'.",
        "input_schema": EMPTY_SCHEMA,
        "strict": True,
    },
]

ORDER_ID = re.compile(r"\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b", re.I)


def order_ids_in(question: str) -> list[str]:
    return [found.lower() for found in ORDER_ID.findall(question)]


def how_long(seconds: float) -> str:
    """As a customer would say it: "about 5 minutes", "about 3 hours"."""
    minutes = int(seconds // 60)
    if minutes < 2:
        return "about a minute" if minutes == 1 else "less than a minute"
    size, unit = next((size, unit) for size, unit in ((1440, "days"), (60, "hours"), (1, "minutes")) if minutes >= 2 * size)
    return f"about {round(minutes / size)} {unit}"


@dataclass
class OrderContext:
    order: Order
    restaurant_name: str
    events: list[OrderEvent]
    rider: dict | None
    now: float = field(default_factory=time.time)


async def load_context(session: AsyncSession, order: Order) -> OrderContext:
    restaurant = await session.get(Restaurant, order.restaurant_id)
    events = list(
        (
            await session.scalars(
                select(OrderEvent).where(OrderEvent.order_id == order.id).order_by(OrderEvent.created_at, OrderEvent.id)
            )
        ).all()
    )
    rider = await followed_rider(get_redis(), order_state(order))
    return OrderContext(order, restaurant.name if restaurant else "the restaurant", events, rider)


class SupportTools:
    def __init__(self, ctx: OrderContext) -> None:
        self.ctx = ctx
        self.used: list[str] = []
        self.results: dict[str, dict] = {}  # what Claude has been shown
        self.report = classify(ctx.order, ctx.events, ctx.rider, ctx.now)

    def run(self, name: str) -> dict[str, Any]:
        handler = getattr(self, f"_{name}", None)
        if name not in {t["name"] for t in TOOL_DEFINITIONS} or handler is None:
            return {"error": f"unknown tool {name}"}
        self.used.append(name)
        self.results[name] = handler()
        return self.results[name]

    def names_another_order(self, question: str) -> bool:
        return any(found != str(self.ctx.order.id) for found in order_ids_in(question))

    def facts(self) -> Facts:
        """What is really true about this order, to check an answer against."""
        order = self.ctx.order
        return Facts(
            status=order.status,
            rider_assigned=order.rider_id is not None,
            eta_minutes=self.report["eta_minutes"],
            is_late=self.report["is_late"],
            reason_codes=frozenset(r["code"] for r in self.report["reasons"]),
            numbers=frozenset(numbers_in(self.results)),
            timing_shown=bool({"get_eta", "get_delay_analysis"} & set(self.used)),
        )

    def run_json(self, name: str) -> str:
        return json.dumps(self.run(name), default=str)

    # ---- tools ----

    def _get_order_status(self) -> dict:
        o = self.ctx.order
        return {
            "status": o.status,
            "meaning": STATUS_MEANING[o.status],
            "payment_status": o.payment_status,
            "rider_assigned": o.rider_id is not None,
            "restaurant": self.ctx.restaurant_name,
            "items": [f"{i.get('quantity', 1)} x {i.get('name', 'item')}" for i in (o.items or [])],
            "total": float(o.total),
            "currency": o.currency,
            "amount_paid": float(o.amount_paid),
            "refund_due": float(o.refund_due),
            "customer_can_cancel": "customer" in ACTORS.get((o.status, "CANCELLED"), ()),  # what they paid is then due back
            "delivered_ago": how_long(self.ctx.now - to_epoch(o.delivered_at)) if o.delivered_at else None,
            "times": {
                "placed": iso(o.created_at),
                "paid": iso(o.paid_at),
                "confirmed_by_restaurant": iso(o.accepted_at),
                "food_ready": iso(o.ready_at),
                "rider_assigned": iso(o.assigned_at),
                "picked_up": iso(o.picked_up_at),
                "delivered": iso(o.delivered_at),
                "cancelled": iso(o.cancelled_at),
            },
            "cancel_reason": o.cancel_reason,
            "now": iso(self.ctx.now),
        }

    def _get_rider_location(self) -> dict:
        o, rider = self.ctx.order, self.ctx.rider
        if o.rider_id is None:
            return {"rider_assigned": False, "note": "No rider has been assigned to this order yet."}
        if o.status in ("DELIVERED", "CANCELLED"):
            return {"rider_assigned": True, "location_known": False, "note": "The order is finished, so the rider is no longer followed."}
        if rider is None:
            return {"rider_assigned": True, "location_known": False, "note": "We have no location from the rider yet."}
        here = (rider["lat"], rider["lng"])
        return {
            "rider_assigned": True,
            "location_known": True,
            "online": rider["online"],
            "seconds_since_last_update": rider.get("seconds_since_ping"),
            "speed_kmh": rider.get("speed_kmh"),
            "km_to_restaurant": round(haversine_km(*here, o.pickup_lat, o.pickup_lng), 2),
            "km_to_customer": round(haversine_km(*here, o.dropoff_lat, o.dropoff_lng), 2),
            "has_picked_up_food": o.status == "PICKED_UP",
        }

    def _get_eta(self) -> dict:
        o = self.ctx.order
        eta = compute_eta(order_state(o), self.ctx.rider, self.ctx.now)
        report = self.report
        promised_in = round((to_epoch(o.promised_at) - self.ctx.now) / 60) if o.promised_at and o.status not in TERMINAL else None
        return {
            "status": o.status,
            "eta_minutes": eta.minutes if eta else None,
            "eta_stage": eta.stage if eta else None,
            "estimated_arrival": eta.as_dict()["at"] if eta else None,
            "promised_by": iso(o.promised_at),
            "promised_in_minutes": promised_in if promised_in and promised_in > 0 else None,
            "is_late": report["is_late"],
            "minutes_late": report["minutes_late"],
            "at_risk_of_being_late": report["at_risk"],
        }

    def _get_delay_analysis(self) -> dict:
        report = self.report
        return {
            "status": self.ctx.order.status,
            "is_late": report["is_late"],
            "at_risk_of_being_late": report["at_risk"],
            "minutes_late": report["minutes_late"],
            "reasons": [
                {"code": r["code"], "reason": r["label"], "evidence": r["detail"], "severity": r["severity"], "resolved": r["resolved"]}
                for r in report["reasons"]
            ],
            "note": None if report["reasons"] else "No delay causes found.",
        }

    def _get_dispatch_history(self) -> dict:
        o, now = self.ctx.order, self.ctx.now
        events: dict[str, list[OrderEvent]] = {}
        for event in self.ctx.events:
            events.setdefault(event.type, []).append(event)

        def count(event_type: str) -> int:
            return len(events.get(event_type, []))

        made = events.get("offer_created", [])
        ready, assigned = to_epoch(o.ready_at), to_epoch(o.assigned_at)
        return {
            "status": o.status,
            "rider_assigned": o.rider_id is not None,
            "offers_made": len(made),
            "offers_timed_out": count("offer_expired"),
            "offers_declined": count("offer_declined"),
            "seconds_a_rider_has_to_answer": settings.offer_timeout_seconds,
            "waiting_for_an_answer": o.status == "READY" and o.rider_id is None and search_state(self.ctx.events, now) == "asking",
            "found_nobody_free_in_range": count("no_rider_available") > 0,  # only some of the searches are noted, so not a number
            "taken_back_from_a_rider": count("rider_released"),
            "minutes_since_ready": int((now - ready) // 60) if ready and o.status == "READY" else None,
            "minutes_from_ready_to_assigned": int((assigned - ready) // 60) if ready and assigned else None,
        }
