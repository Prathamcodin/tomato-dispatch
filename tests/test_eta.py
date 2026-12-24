"""The ETA in every state of an order, against numbers worked out on paper and not with the code's own functions.

One straight kilometre is 1.3 km of road, and at the usual 20 km/h that takes 234 s. A handover takes 90 s, finding a rider
120 s as long as nothing else is known, a confirmation 60 s."""

import pytest

from app.tracking.eta import Eta, compute_eta, promised_seconds

KM = 1 / 111.195  # one kilometre of latitude
KITCHEN, DOOR = (12.97, 77.59), (12.97 + 3 * KM, 77.59)  # 3 km: a ride of 702 s
NOW = 1_800_000_000.0


def order(status: str, **more: object) -> dict:
    return {"id": "o", "status": status, "rider_id": None, "prep_minutes": 15, "assigned_at": NOW - 60, "pickup_lat": KITCHEN[0], "pickup_lng": KITCHEN[1],
            "dropoff_lat": DOOR[0], "dropoff_lng": DOOR[1], **more}  # fmt: skip


def rider(km_north: float, **more: object) -> dict:
    return {"id": "r", "lat": KITCHEN[0] + km_north * KM, "lng": KITCHEN[1], "orders": [], **more}


TAKEN = {"rider_id": "r"}


@pytest.mark.parametrize(
    ("what", "state", "who", "seconds", "stage"),
    [
        ("just placed", order("PLACED"), None, 60 + 900 + 120 + 90 + 702, "awaiting_confirmation"),
        ("placed where riders are short", order("PLACED", usual_extra=600), None, 60 + 900 + 600 + 90 + 702, "awaiting_confirmation"),
        ("no word about the kitchen", order("PLACED", prep_minutes=None), None, 60 + 900 + 120 + 90 + 702, "awaiting_confirmation"),
        ("five minutes in the kitchen", order("ACCEPTED", accepted_at=NOW - 300), None, 600 + 120 + 90 + 702, "preparing"),
        ("the kitchen is late already", order("ACCEPTED", accepted_at=NOW - 1200), None, 60 + 120 + 90 + 702, "preparing"),
        ("ready, nobody yet", order("READY"), None, 120 + 90 + 702, "finding_rider"),
        ("ready, and usually it takes long", order("READY", usual_extra=1500), None, 1500 + 90 + 702, "finding_rider"),
        ("a rider who is not ours says nothing", order("READY"), rider(1), 120 + 90 + 702, "finding_rider"),
        ("a rider 2 km from the kitchen", order("READY", **TAKEN), rider(-2), 468 + 90 + 702, "rider_to_restaurant"),
        ("a rider we cannot see", order("READY", **TAKEN), None, 120 + 90 + 702, "rider_to_restaurant"),
        ("a rider without a position", order("READY", **TAKEN), {"id": "r", "lat": None, "lng": None}, 120 + 90 + 702, "rider_to_restaurant"),
        ("a kilometre from the door", order("PICKED_UP", **TAKEN), rider(2), 234, "on_the_way"),
        ("at the door", order("PICKED_UP", **TAKEN), rider(3), 0, "on_the_way"),
        ("picked up, and not seen since", order("PICKED_UP", picked_up_at=NOW - 120, **TAKEN), None, 702 - 120, "on_the_way"),
        ("not seen for a long time", order("PICKED_UP", picked_up_at=NOW - 1200, **TAKEN), None, 60, "on_the_way"),
        ("delivered", order("DELIVERED", **TAKEN), rider(3), 0, "delivered"),
    ],
)
def test_the_eta_in_every_state(what, state, who, seconds, stage):
    eta = compute_eta(state, who, NOW)
    assert abs(eta.seconds - seconds) <= 1 and eta.stage == stage and eta.at == NOW + eta.seconds


def test_a_cancelled_order_has_no_eta():
    assert compute_eta(order("CANCELLED"), None, NOW) is None


@pytest.mark.parametrize(
    ("measured", "seconds"),
    [
        ({"ride_kmh": 40.0}, 117),
        ({"ride_kmh": 40.0, "speed_kmh": 0}, 117),  # at a red light: what counts is how they ride
        ({"ride_kmh": 3.0}, 585),  # never slower than 8 km/h
        ({"ride_kmh": 90.0}, 104),  # and never faster than 45
        ({"speed_kmh": 30.0}, 156),
        ({"speed_kmh": 60.0}, 104),
        ({"speed_kmh": 8.0}, 585),
        ({"speed_kmh": 5.0}, 234),  # they stand or crawl: that says nothing about the ride
        ({"speed_kmh": "fast"}, 234),
        ({}, 234),
    ],
)
def test_the_speed_is_the_riders_own(measured, seconds):
    assert abs(compute_eta(order("PICKED_UP", **TAKEN), rider(2, **measured), NOW).seconds - seconds) <= 1


def test_every_stop_before_my_own_door_counts():
    """Their own speed for the first leg, and the usual one from then on: nobody knows how the rest will go."""
    first = {**order("PICKED_UP", **TAKEN), "id": "first", "assigned_at": NOW - 600, "dropoff_lat": KITCHEN[0] + KM}
    mine = order("PICKED_UP", **TAKEN)
    carrying = rider(0, ride_kmh=40.0, orders=[first, mine, {**first, "id": "old", "status": "DELIVERED"}])
    assert abs(compute_eta(mine, carrying, NOW).seconds - (117 + 90 + 468)) <= 1
    assert abs(compute_eta(first, carrying, NOW).seconds - 117) <= 1  # and the other customer does not wait for me


@pytest.mark.parametrize(("seconds", "minutes"), [(0, 0), (1, 1), (60, 1), (61, 2), (600, 10)])
def test_minutes_are_rounded_up(seconds, minutes):
    assert Eta(seconds, "on_the_way", NOW).minutes == minutes


def test_what_is_promised_has_five_minutes_to_spare():
    assert promised_seconds(KITCHEN, DOOR, 15) == pytest.approx(60 + 900 + 120 + 90 + 702 + 300, abs=1)
    assert promised_seconds(KITCHEN, DOOR, 20, usual_extra=900) == pytest.approx(60 + 1200 + 900 + 90 + 702 + 300, abs=1)
