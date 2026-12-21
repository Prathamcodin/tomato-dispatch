"""Delay classification for ops (and the facts behind "why is my order late?").

Rules work on real timestamps and events only, so every reason comes with its evidence.
Each order gets: is_late (past the time we promised), at_risk (the current ETA lands after
the promise), minutes_late, and reasons ranked by severity (3 = main cause).
"""

import time
from collections import Counter
from dataclasses import asdict, dataclass

from app.core.geo import haversine_km
from app.core.time import iso, to_epoch
from app.models import Order, OrderEvent
from app.tracking.eta import compute_eta
from app.tracking.state import order_state

KITCHEN_GRACE_SECONDS = 180
CONFIRMATION_GRACE_SECONDS = 180
PAYMENT_GRACE_SECONDS = 120
ASSIGNMENT_GRACE_SECONDS = 180
STATIONARY_SECONDS = 180
LONG_TRIP_KM = 7.0
FAR_FROM_RESTAURANT_KM = 3.0

LABELS = {
    "PAYMENT_PENDING": "Waiting for payment",
    "RESTAURANT_CONFIRMATION_DELAY": "Restaurant has not confirmed yet",
    "KITCHEN_DELAY": "Kitchen is slower than usual",
    "NO_RIDER_NEARBY": "No free rider near the restaurant",
    "RIDERS_NOT_ACCEPTING": "Nearby riders did not accept in time",
    "ASSIGNMENT_DELAY": "Finding a rider took long",
    "RIDER_OFFLINE": "Lost contact with the rider",
    "RIDER_REASSIGNED": "Had to switch to another rider",
    "RIDER_FAR_FROM_RESTAURANT": "Rider is far from the restaurant",
    "RIDER_STATIONARY": "Rider has not moved for a while",
    "SLOW_TRAFFIC": "Slow traffic on the way",
    "HIGH_DEMAND": "Very busy right now",
    "LONG_DISTANCE": "Long delivery distance",
}


@dataclass
class Reason:
    code: str
    label: str
    detail: str
    severity: int


def _reason(code: str, detail: str, severity: int) -> Reason:
    return Reason(code, LABELS[code], detail, severity)


def _minutes(seconds: float) -> int:
    return max(1, round(seconds / 60))


def classify(order: Order, events: list[OrderEvent], rider: dict | None, now: float | None = None) -> dict:
    now = now if now is not None else time.time()
    status = order.status
    reasons: list[Reason] = []
    counts = Counter(e.type for e in events)
    surge_levels = {(e.data or {}).get("surge", {}).get("level") for e in events if e.type in ("offer_created", "no_rider_available")}

    created = to_epoch(order.created_at) or now
    paid = to_epoch(order.paid_at)
    accepted = to_epoch(order.accepted_at)
    ready = to_epoch(order.ready_at)
    assigned = to_epoch(order.assigned_at)
    picked = to_epoch(order.picked_up_at)
    prep = order.prep_minutes * 60

    if status == "PLACED" and order.payment_status != "PAID" and now - created > PAYMENT_GRACE_SECONDS:
        reasons.append(_reason("PAYMENT_PENDING", f"Payment not confirmed {_minutes(now - created)} min after ordering", 3))
    if status == "PLACED" and order.payment_status == "PAID" and paid and now - paid > CONFIRMATION_GRACE_SECONDS:
        reasons.append(_reason("RESTAURANT_CONFIRMATION_DELAY", f"Paid {_minutes(now - paid)} min ago, still not confirmed", 3))

    if accepted:
        kitchen_time = (ready or now) - accepted
        if (status == "ACCEPTED" or ready) and kitchen_time > prep + KITCHEN_GRACE_SECONDS:
            reasons.append(
                _reason(
                    "KITCHEN_DELAY",
                    f"Usual prep time is {order.prep_minutes} min; this one {'took' if ready else 'has taken'} {_minutes(kitchen_time)} min",
                    3 if status == "ACCEPTED" else 2,
                )
            )

    expired = counts.get("offer_expired", 0)
    declined = counts.get("offer_declined", 0)
    no_rider = counts.get("no_rider_available", 0)
    if ready:
        waited = (assigned or now) - ready
        if status == "READY" and order.rider_id is None:
            if expired + declined >= 1:
                reasons.append(_reason("RIDERS_NOT_ACCEPTING", f"{expired + declined} rider offer(s) timed out or were declined", 3))
            if no_rider:
                reasons.append(_reason("NO_RIDER_NEARBY", f"No free rider in range on {no_rider} search(es)", 3))
            if waited > ASSIGNMENT_GRACE_SECONDS and not (expired + declined or no_rider):
                reasons.append(_reason("ASSIGNMENT_DELAY", f"Waiting {_minutes(waited)} min for a rider", 2))
        elif waited > ASSIGNMENT_GRACE_SECONDS:
            detail = f"Took {_minutes(waited)} min to assign a rider"
            if expired + declined:
                detail += f" ({expired + declined} offer(s) timed out or were declined)"
            reasons.append(_reason("ASSIGNMENT_DELAY", detail, 2))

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

    if counts.get("rider_reassigned") and status in ("READY", "PICKED_UP"):
        reasons.append(
            _reason("RIDER_REASSIGNED", "The first rider stopped sending their location before pickup, so a new rider was found", 2)
        )
    if surge_levels & {"busy", "surge"}:
        reasons.append(_reason("HIGH_DEMAND", "More orders than free riders near the restaurant", 1))
    trip = haversine_km(order.pickup_lat, order.pickup_lng, order.dropoff_lat, order.dropoff_lng)
    if trip > LONG_TRIP_KM:
        reasons.append(_reason("LONG_DISTANCE", f"The trip is {trip:.1f} km in a straight line", 1))

    promised = to_epoch(order.promised_at)
    eta = compute_eta(order_state(order), rider, now)
    if status == "DELIVERED":
        finished = to_epoch(order.delivered_at) or now
        late_seconds = (finished - promised) if promised else 0
        is_late = late_seconds > 0
        at_risk = False
    elif status == "CANCELLED":
        late_seconds, is_late, at_risk = 0, False, False
    else:
        expected = now + (eta.seconds if eta else 0)
        late_seconds = (now - promised) if promised and now > promised else 0
        is_late = bool(promised and now > promised)
        at_risk = bool(promised and expected > promised)
        if at_risk and not is_late:
            late_seconds = 0

    reasons.sort(key=lambda r: -r.severity)
    return {
        "is_late": is_late,
        "at_risk": at_risk,
        "minutes_late": int(late_seconds // 60) if late_seconds > 0 else 0,
        "promised_at": order.promised_at,
        "promised_at_iso": iso(order.promised_at),
        "eta_minutes": eta.minutes if eta else None,
        "primary": asdict(reasons[0]) if reasons else None,
        "reasons": [asdict(r) for r in reasons],
    }
