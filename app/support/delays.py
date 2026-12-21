"""Delay classification for ops (and the facts behind "why is my order late?").

Rules work on real timestamps and events only, so every reason comes with its evidence.
Each order gets: is_late (past the time we promised), at_risk (the current ETA lands after
the promise), minutes_late, and reasons ranked by severity (3 = main cause).

Two kinds of reasons:
  what is happening now     "the kitchen has taken 30 min", "no GPS update from the rider"
  the parts that are over   payment, confirmation, kitchen, finding a rider, collecting, the ride: each is compared
                            with the time our promise allowed for it

A late delivery always has a main cause: the part that overran its share of the promise the most.
"""

import time
from collections import Counter
from dataclasses import asdict, dataclass

from app.core.config import settings
from app.core.geo import haversine_km
from app.core.time import iso, to_epoch
from app.models import Order, OrderEvent
from app.tracking.eta import (
    ASSIGNMENT_ESTIMATE_SECONDS,
    CONFIRMATION_ESTIMATE_SECONDS,
    HANDOVER_SECONDS,
    compute_eta,
    travel_seconds,
)
from app.tracking.state import order_state

# From when each part counts as slow.
PAYMENT_SLOW_SECONDS = 120
CONFIRMATION_SLOW_SECONDS = 180
KITCHEN_GRACE_SECONDS = 180  # on top of the usual prep time
ASSIGNMENT_SLOW_SECONDS = 180
COLLECTING_SLOW_SECONDS = 600
RIDE_GRACE_SECONDS = 300  # on top of the usual riding time
STATIONARY_SECONDS = 180
LONG_TRIP_KM = 7.0
FAR_FROM_RESTAURANT_KM = 3.0

LABELS = {
    "PAYMENT_PENDING": "Waiting for payment",
    "RESTAURANT_CONFIRMATION_DELAY": "Restaurant has not confirmed yet",
    "KITCHEN_DELAY": "Kitchen is slower than usual",
    "NO_RIDER_NEARBY": "No free rider near the restaurant",
    "WAITING_FOR_RIDER_ANSWER": "A rider has been asked and is deciding",
    "RIDERS_NOT_ACCEPTING": "Nearby riders did not accept in time",
    "ASSIGNMENT_DELAY": "Finding a rider took long",
    "RIDER_OFFLINE": "Lost contact with the rider",
    "RIDER_REASSIGNED": "Had to switch to another rider",
    "RIDER_FAR_FROM_RESTAURANT": "Rider is far from the restaurant",
    "RIDER_STATIONARY": "Rider has not moved for a while",
    "SLOW_PICKUP": "Collecting the food took long",
    "SLOW_TRAFFIC": "Slow traffic on the way",
    "SLOW_RIDE": "The ride took longer than usual",
    "HIGH_DEMAND": "Very busy right now",
    "LONG_DISTANCE": "Long delivery distance",
}
# The same causes once that part is over.
PAST_LABELS = {
    "PAYMENT_PENDING": "The payment came late",
    "RESTAURANT_CONFIRMATION_DELAY": "The restaurant was slow to confirm",
    "KITCHEN_DELAY": "The kitchen was slower than usual",
    "NO_RIDER_NEARBY": "There was no free rider near the restaurant at first",
    "HIGH_DEMAND": "It was very busy",
}


@dataclass
class Reason:
    code: str
    label: str
    detail: str
    severity: int
    resolved: bool  # history: it slowed the order down, and it is over (the kitchen finished, a rider was found)


def _reason(code: str, detail: str, severity: int, *, over: bool = False) -> Reason:
    return Reason(code, (PAST_LABELS.get(code) if over else None) or LABELS[code], detail, severity, over)


def _minutes(seconds: float) -> int:
    return max(1, round(seconds / 60))


@dataclass(frozen=True)
class Part:
    """One part of the delivery, and it is over."""

    code: str
    detail: str
    took: float  # seconds
    allowed: float  # what the promised time allows for it
    slow_after: float

    @property
    def overran(self) -> float:
        return self.took - self.allowed


def _finished_parts(order: Order, released: bool, unanswered: str) -> list[Part]:
    """The parts of this delivery that are over, the one that overran most first."""
    created, paid, accepted = to_epoch(order.created_at), to_epoch(order.paid_at), to_epoch(order.accepted_at)
    ready, assigned = to_epoch(order.ready_at), to_epoch(order.assigned_at)
    picked, delivered = to_epoch(order.picked_up_at), to_epoch(order.delivered_at)
    trip = haversine_km(order.pickup_lat, order.pickup_lng, order.dropoff_lat, order.dropoff_lng)
    prep, ride = order.prep_minutes * 60, travel_seconds(trip, settings.default_speed_kmh)
    finding = "The first rider could not collect the food; it took {} min in all to find another" if released else "Took {} min to assign a rider"
    found = [
        ("PAYMENT_PENDING", created, paid, CONFIRMATION_ESTIMATE_SECONDS, PAYMENT_SLOW_SECONDS, "The payment came {} min after the order"),
        ("RESTAURANT_CONFIRMATION_DELAY", paid, accepted, CONFIRMATION_ESTIMATE_SECONDS, CONFIRMATION_SLOW_SECONDS,
         "The restaurant confirmed {} min after the payment"),
        ("KITCHEN_DELAY", accepted, ready, prep, prep + KITCHEN_GRACE_SECONDS,
         f"Usual prep time is {order.prep_minutes} min; this one took {{}} min"),
        ("RIDER_REASSIGNED" if released else "ASSIGNMENT_DELAY", ready, assigned, ASSIGNMENT_ESTIMATE_SECONDS, ASSIGNMENT_SLOW_SECONDS,
         finding + unanswered),
        ("SLOW_PICKUP", assigned, picked, HANDOVER_SECONDS, COLLECTING_SLOW_SECONDS, "The rider needed {} min to collect the food"),
        ("SLOW_RIDE", picked, delivered, ride, ride + RIDE_GRACE_SECONDS, f"The ride took {{}} min; usually it is {_minutes(ride)} min"),
    ]  # fmt: skip
    parts = [
        Part(code, detail.format(_minutes(end - start)), end - start, allowed, slow_after)
        for code, start, end, allowed, slow_after, detail in found
        if start is not None and end is not None
    ]
    return sorted(parts, key=lambda part: -part.overran)


SEARCH_EVENTS = ("offer_created", "offer_expired", "offer_declined", "rider_assigned", "rider_released", "no_rider_available")


def search_state(events: list[OrderEvent], now: float) -> str:
    """Where the search for a rider stands: "asking" (an offer is open), "nobody_free" (the latest search found nobody),
    or "between" (an offer just ended, or nothing has happened yet)."""
    answered = {str((e.data or {}).get("offer_id")) for e in events if e.type in ("offer_expired", "offer_declined", "rider_assigned")}
    for event in reversed([e for e in events if e.type in SEARCH_EVENTS]):
        if event.type == "no_rider_available":
            return "nobody_free"
        if event.type == "offer_created":
            fresh = now - (to_epoch(event.created_at) or now) < settings.offer_timeout_seconds
            return "asking" if fresh and str((event.data or {}).get("offer_id")) not in answered else "between"
        return "between"
    return "between"


def classify(order: Order, events: list[OrderEvent], rider: dict | None, now: float | None = None) -> dict:
    now = now if now is not None else time.time()
    status = order.status
    over = status in ("DELIVERED", "CANCELLED")
    counts = Counter(e.type for e in events)
    surge_levels = {(e.data or {}).get("surge", {}).get("level") for e in events if e.type in ("offer_created", "no_rider_available")}

    # ---- how late?
    promised = to_epoch(order.promised_at)
    eta = compute_eta(order_state(order), rider, now)
    late_seconds, at_risk = 0.0, False
    if promised and status == "DELIVERED":
        late_seconds = max(0.0, (to_epoch(order.delivered_at) or now) - promised)
    elif promised and not over:
        late_seconds = max(0.0, now - promised)
        at_risk = now + (eta.seconds if eta else 0) > promised
    is_late = late_seconds > 0

    # ---- what is happening now?
    reasons: list[Reason] = []
    created = to_epoch(order.created_at) or now
    paid, accepted, ready = to_epoch(order.paid_at), to_epoch(order.accepted_at), to_epoch(order.ready_at)
    picked = to_epoch(order.picked_up_at)
    ignored = counts.get("offer_expired", 0) + counts.get("offer_declined", 0)

    if status == "PLACED" and order.payment_status != "PAID" and now - created > PAYMENT_SLOW_SECONDS:
        reasons.append(_reason("PAYMENT_PENDING", f"Payment not confirmed {_minutes(now - created)} min after ordering", 3))
    if status == "PLACED" and order.payment_status == "PAID" and paid and now - paid > CONFIRMATION_SLOW_SECONDS:
        reasons.append(_reason("RESTAURANT_CONFIRMATION_DELAY", f"Paid {_minutes(now - paid)} min ago, still not confirmed", 3))
    if status == "ACCEPTED" and accepted and now - accepted > order.prep_minutes * 60 + KITCHEN_GRACE_SECONDS:
        detail = f"Usual prep time is {order.prep_minutes} min; this one has taken {_minutes(now - accepted)} min"
        reasons.append(_reason("KITCHEN_DELAY", detail, 3))

    if status == "READY" and order.rider_id is None and ready:
        # What is true now comes from the latest step of the search; earlier ones are history. A search that found
        # nobody, followed by an offer, means somebody was found: saying "no rider nearby" then would be untrue.
        waited, search = now - ready, search_state(events, now)
        if ignored:
            reasons.append(_reason("RIDERS_NOT_ACCEPTING", f"{ignored} rider offer(s) timed out or were declined", 3))
        if search == "asking":
            reasons.append(_reason("WAITING_FOR_RIDER_ANSWER", f"Offered to a rider, who has up to {settings.offer_timeout_seconds} s to answer", 2))
        if search == "nobody_free":
            reasons.append(_reason("NO_RIDER_NEARBY", f"No free rider in range so far, after {_minutes(waited)} min", 3))
        elif counts.get("no_rider_available"):
            reasons.append(_reason("NO_RIDER_NEARBY", "At first no free rider was in range", 1, over=True))
        if waited > ASSIGNMENT_SLOW_SECONDS and not ignored and search != "nobody_free":
            reasons.append(_reason("ASSIGNMENT_DELAY", f"Waiting {_minutes(waited)} min for a rider", 2))

    if order.rider_id and status in ("READY", "PICKED_UP"):
        if rider is None or not rider.get("online"):
            silent = rider.get("seconds_since_ping") if rider else None
            detail = f"No GPS update from the rider for {int(silent)} s" if silent else "No GPS updates from the rider"
            reasons.append(_reason("RIDER_OFFLINE", detail, 3))
        else:
            here = (rider["lat"], rider["lng"])
            if status == "READY":
                gap = haversine_km(*here, order.pickup_lat, order.pickup_lng)
                if gap > FAR_FROM_RESTAURANT_KM:
                    reasons.append(_reason("RIDER_FAR_FROM_RESTAURANT", f"Rider is {gap:.1f} km from the restaurant", 2))
            moved_at = rider.get("moved_at")
            if status == "PICKED_UP" and moved_at and now - moved_at > STATIONARY_SECONDS:
                reasons.append(_reason("RIDER_STATIONARY", f"Rider has not moved for {_minutes(now - moved_at)} min", 2))
            elif status == "PICKED_UP" and picked and now - picked > 300 and 0 < (rider.get("speed_kmh") or 0) < 10:
                reasons.append(_reason("SLOW_TRAFFIC", f"Rider is moving at about {rider['speed_kmh']:.0f} km/h", 1))

    # ---- which of the parts that are over took too long?
    released = counts.get("rider_released", 0) > 0
    unanswered = f" ({ignored} offer(s) timed out or were declined)" if ignored else ""
    for i, part in enumerate(_finished_parts(order, released, unanswered)):
        if i == 0 and is_late and status == "DELIVERED":
            reasons.append(_reason(part.code, part.detail, 3, over=True))
        elif part.took > part.slow_after:
            reasons.append(_reason(part.code, part.detail, 2, over=True))
    if released and status != "CANCELLED" and all(r.code != "RIDER_REASSIGNED" for r in reasons):
        takes = "took" if order.rider_id else "takes"
        reasons.append(_reason("RIDER_REASSIGNED", f"The first rider could not collect the food, so another one {takes} over", 2,
                               over=order.rider_id is not None))  # fmt: skip

    # ---- and what made it harder?
    if surge_levels & {"busy", "surge"}:
        reasons.append(_reason("HIGH_DEMAND", "More orders than free riders near the restaurant", 1, over=over))
    trip = haversine_km(order.pickup_lat, order.pickup_lng, order.dropoff_lat, order.dropoff_lng)
    if trip > LONG_TRIP_KM:
        reasons.append(_reason("LONG_DISTANCE", f"The trip is {trip:.1f} km in a straight line", 1, over=over))

    reasons.sort(key=lambda r: (-r.severity, r.resolved))  # the main cause first; of two as bad, the one still going on
    return {
        "is_late": is_late,
        "at_risk": at_risk,
        "minutes_late": int(late_seconds // 60),
        "promised_at": order.promised_at,
        "promised_at_iso": iso(order.promised_at),
        "eta_minutes": eta.minutes if eta else None,
        "primary": asdict(reasons[0]) if reasons else None,
        "reasons": [asdict(r) for r in reasons],
    }
