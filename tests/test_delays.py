"""Why is it late? The reasons while an order is still open, each limit tried from both sides. (The parts of a delivery that is
over are in test_ops.py.)"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.models import Order, OrderEvent
from app.support.delays import _minutes, classify

KM, KITCHEN, NOW = 1 / 111.195, (12.97, 77.59), 1_800_000_000.0


def ago(minutes: float) -> datetime:
    return datetime.fromtimestamp(NOW - minutes * 60, UTC)


def order(status: str, *, rider: bool = False, km: float = 2.0, promised: float = -30, **times: object) -> Order:
    """Two kilometres away, 15 minutes in the kitchen, promised for in half an hour. Times are minutes ago."""
    steps = {f"{step}_at": ago(minutes) for step, minutes in ({"created": 1} | times).items() if isinstance(minutes, (int, float))}
    return Order(id=uuid.uuid4(), customer_id=uuid.uuid4(), restaurant_id=uuid.uuid4(), rider_id=uuid.uuid4() if rider else None, status=status,
                 payment_status=times.get("payment", "PAID"), total=Decimal(100), version=1, prep_minutes=15, promised_at=ago(promised),
                 pickup_lat=KITCHEN[0], pickup_lng=KITCHEN[1], dropoff_lat=KITCHEN[0] + km * KM, dropoff_lng=KITCHEN[1], **steps)  # fmt: skip


def rider(km_away: float = 0.5, **more: object) -> dict:
    return {"id": "r", "lat": KITCHEN[0] - km_away * KM, "lng": KITCHEN[1], "online": True, "moved_at": NOW - 5, "speed_kmh": 20.0, **more}


def happened(*events: tuple) -> list[OrderEvent]:
    """(what, minutes ago, its data)"""
    return [OrderEvent(type=kind, created_at=ago(minutes), data=data[0] if data else {}) for kind, minutes, *data in events]


def reasons(an_order: Order, events: list[OrderEvent] = [], who: dict | None = None) -> dict[str, tuple[int, bool]]:  # noqa: B006
    return {r["code"]: (r["severity"], r["resolved"]) for r in classify(an_order, events, who, NOW)["reasons"]}


OFFER = {"offer_id": "x", "surge": {"level": "normal"}}


@pytest.mark.parametrize(
    ("what", "an_order", "events", "who", "expected"),
    [
        ("not paid, and it is early", order("PLACED", payment="PENDING", created=1.9), [], None, {}),
        ("not paid after two minutes", order("PLACED", payment="PENDING", created=2.1), [], None, {"PAYMENT_PENDING": (3, False)}),
        ("a payment that failed", order("PLACED", payment="FAILED", created=9, paid=8), [], None, {"PAYMENT_PENDING": (3, False)}),
        ("paid a moment ago", order("PLACED", created=9, paid=2.9), [], None, {"PAYMENT_PENDING": (2, True)}),
        ("the restaurant does not look", order("PLACED", created=4, paid=3.1), [], None, {"RESTAURANT_CONFIRMATION_DELAY": (3, False)}),
        ("in the kitchen", order("ACCEPTED", created=18, paid=18, accepted=17.9), [], None, {}),
        ("in the kitchen for too long", order("ACCEPTED", created=19, paid=19, accepted=18.1), [], None, {"KITCHEN_DELAY": (3, False)}),
        ("ready for three minutes", order("READY", ready=2.9), [], None, {}),
        ("ready for longer", order("READY", ready=3.1), [], None, {"ASSIGNMENT_DELAY": (2, False)}),
        ("nobody is free", order("READY", ready=4), happened(("no_rider_available", 4)), None, {"NO_RIDER_NEARBY": (3, False)}),
        ("somebody is thinking", order("READY", ready=1), happened(("offer_created", 0.1, OFFER)), None, {"WAITING_FOR_RIDER_ANSWER": (2, False)}),
        ("somebody was asked long ago", order("READY", ready=2), happened(("offer_created", 1, OFFER)), None, {}),
        ("nobody was free, now somebody thinks", order("READY", ready=1), happened(("no_rider_available", 1), ("offer_created", 0.1, OFFER)), None,
         {"WAITING_FOR_RIDER_ANSWER": (2, False), "NO_RIDER_NEARBY": (1, True)}),
        ("one ignored it", order("READY", ready=4), happened(("offer_created", 4, OFFER), ("offer_expired", 3, OFFER)), None, {"RIDERS_NOT_ACCEPTING": (3, False)}),
        ("one said no", order("READY", ready=4), happened(("offer_created", 4, OFFER), ("offer_declined", 3, OFFER)), None, {"RIDERS_NOT_ACCEPTING": (3, False)}),
        ("the rider is near", order("READY", rider=True, ready=1, assigned=1), [], rider(2.9), {}),
        ("the rider is near, and was found long ago", order("READY", rider=True, ready=4, assigned=3.5), [], rider(1), {}),
        ("the rider is far", order("READY", rider=True, ready=1, assigned=1), [], rider(3.1), {"RIDER_FAR_FROM_RESTAURANT": (2, False)}),
        ("the rider is silent", order("READY", rider=True, ready=1, assigned=1), [], rider(online=False, seconds_since_ping=75), {"RIDER_OFFLINE": (3, False)}),
        ("no word from the rider at all", order("PICKED_UP", rider=True, picked_up=1), [], None, {"RIDER_OFFLINE": (3, False)}),
        ("on the way, far from the kitchen", order("PICKED_UP", rider=True, picked_up=1), [], rider(9), {}),
        ("standing for a moment", order("PICKED_UP", rider=True, picked_up=6), [], rider(moved_at=NOW - 170, speed_kmh=0), {}),
        ("standing still", order("PICKED_UP", rider=True, picked_up=6), [], rider(moved_at=NOW - 190, speed_kmh=0), {"RIDER_STATIONARY": (2, False)}),
        ("standing at the kitchen", order("READY", rider=True, ready=1, assigned=1), [], rider(moved_at=NOW - 900), {}),
        ("crawling", order("PICKED_UP", rider=True, picked_up=5.1), [], rider(speed_kmh=9.0), {"SLOW_TRAFFIC": (1, False)}),
        ("crawling, but only just left", order("PICKED_UP", rider=True, picked_up=4.9), [], rider(speed_kmh=9.0), {}),
        ("riding", order("PICKED_UP", rider=True, picked_up=9), [], rider(speed_kmh=11.0), {}),
        ("a calm evening", order("READY", ready=1), happened(("no_rider_available", 1, {"surge": {"level": "normal"}})), None, {"NO_RIDER_NEARBY": (3, False)}),
        ("a busy one", order("READY", ready=1), happened(("no_rider_available", 1, {"surge": {"level": "busy"}})), None, {"NO_RIDER_NEARBY": (3, False), "HIGH_DEMAND": (1, False)}),
        ("a long way", order("ACCEPTED", accepted=1, km=7.1), [], None, {"LONG_DISTANCE": (1, False)}),
        ("not so long", order("ACCEPTED", accepted=1, km=6.9), [], None, {}),
        ("the first rider gave up", order("READY", ready=1), happened(("rider_released", 1)), None, {"RIDER_REASSIGNED": (2, False)}),
        ("and there is another one", order("READY", rider=True, ready=2, assigned=1), happened(("rider_released", 1)), rider(), {"RIDER_REASSIGNED": (2, True)}),
        ("cancelled", order("CANCELLED", created=60, promised=30), happened(("rider_released", 50)), None, {}),
    ],
)  # fmt: skip
def test_every_reason_from_the_moment_it_is_true(what, an_order, events, who, expected):
    assert reasons(an_order, events, who) == expected, what


@pytest.mark.parametrize(
    ("an_order", "events", "who", "words"),
    [
        (order("PLACED", payment="PENDING", created=7), [], None, "Payment not confirmed 7 min after ordering"),
        (order("PLACED", created=9, paid=8), [], None, "Paid 8 min ago, still not confirmed"),
        (order("ACCEPTED", accepted=25), [], None, "Usual prep time is 15 min; this one has taken 25 min"),
        (order("READY", ready=6), happened(("offer_expired", 4, OFFER), ("offer_declined", 3, OFFER)), None, "2 rider offer(s) timed out or were declined"),
        (order("READY", ready=6), happened(("no_rider_available", 1)), None, "No free rider in range so far, after 6 min"),
        (order("READY", rider=True, ready=1, assigned=1), [], rider(4.2), "Rider is 4.2 km from the restaurant"),
        (order("READY", rider=True, ready=1, assigned=1), [], rider(online=False, seconds_since_ping=75), "No GPS update from the rider for 75 s"),
        (order("PICKED_UP", rider=True, picked_up=9), [], rider(moved_at=NOW - 300), "Rider has not moved for 5 min"),
        (order("PICKED_UP", rider=True, ready=12, assigned=4, picked_up=3), happened(("offer_expired", 9, OFFER), ("offer_declined", 7, OFFER)), rider(),
         "Took 8 min to assign a rider (2 offer(s) timed out or were declined)"),
        (order("READY", ready=1), happened(("rider_released", 1)), None, "The first rider could not collect the food, so another one takes over"),
        (order("READY", rider=True, ready=2, assigned=1), happened(("rider_released", 1)), rider(), "The first rider could not collect the food, so another one took over"),
    ],
)  # fmt: skip
def test_every_reason_comes_with_its_evidence(an_order, events, who, words):
    assert classify(an_order, events, who, NOW)["primary"]["detail"] == words


@pytest.mark.parametrize(("seconds", "minutes"), [(5, 1), (60, 1), (100, 2), (600, 10)])
def test_nobody_is_told_that_something_took_no_minutes(seconds, minutes):
    assert _minutes(seconds) == minutes


@pytest.mark.parametrize(
    ("an_order", "late", "at_risk", "minutes"),
    [
        (order("ACCEPTED", accepted=1, promised=-60), False, False, 0),
        (order("ACCEPTED", accepted=1, promised=-10), False, True, 0),  # 26 more minutes: it cannot be there in ten
        (order("ACCEPTED", accepted=1, promised=7.5), True, True, 7),
        (order("DELIVERED", rider=True, delivered=10, promised=12.5), True, False, 2),
        (order("DELIVERED", rider=True, delivered=10, promised=9), False, False, 0),
        (order("CANCELLED", promised=20), False, False, 0),
    ],
)
def test_how_late_it_is(an_order, late, at_risk, minutes):
    report = classify(an_order, [], None, NOW)
    assert (report["is_late"], report["at_risk"], report["minutes_late"]) == (late, at_risk, minutes)
