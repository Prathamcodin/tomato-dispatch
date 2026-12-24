"""Distances, directions and places in the shapes people send them in. Pure functions."""

import math
import random

import pytest

from app.core.forgiving import NotAPlace, find_point, find_text, rename
from app.core.geo import bearing_deg, haversine_km, move_towards, offset_point, random_point_near

BENGALURU, DELHI = (12.9716, 77.5946), (28.6139, 77.2090)


@pytest.mark.parametrize(
    ("a", "b", "km"),
    [
        (BENGALURU, BENGALURU, 0),
        ((0, 0), (0, 180), math.pi * 6371.0088),  # half way around
        ((90, 0), (-90, 0), math.pi * 6371.0088),
        ((12, 77), (13, 77), 111.195),
        ((60, 10), (60, 11), 55.6),  # a degree of longitude is half as long up there
        (BENGALURU, DELHI, 1739.9),
    ],
)
def test_distances(a, b, km):
    assert haversine_km(*a, *b) == pytest.approx(km, rel=1e-3, abs=1e-9) == haversine_km(*b, *a)


@pytest.mark.parametrize("bearing", [0, 45, 90, 135, 180, 225, 270, 315])
@pytest.mark.parametrize("start", [BENGALURU, (-33.9, 18.4), (59.9, 10.7), (0.0, 179.99)])
def test_going_somewhere_and_measuring_the_way_is_the_same(start, bearing):
    there = offset_point(*start, 5.0, bearing)
    assert haversine_km(*start, *there) == pytest.approx(5.0, abs=1e-6)
    assert bearing_deg(*start, *there) == pytest.approx(bearing, abs=0.01) or bearing_deg(*start, *there) == pytest.approx(360, abs=0.01)
    assert -180 <= there[1] <= 180


def test_riding_towards_a_place_ends_there():
    here, steps = BENGALURU, 0
    goal = offset_point(*BENGALURU, 2.0, 60)
    arrived = False
    while not arrived:
        before = haversine_km(*here, *goal)
        *here, arrived = move_towards(*here, *goal, 0.3)
        steps += 1
        assert before - haversine_km(*here, *goal) == pytest.approx(min(0.3, before), abs=1e-6)
    assert steps == 7 and tuple(here) == goal


def test_random_places_are_all_around_and_never_too_far():
    rng = random.Random(3)
    distances = [haversine_km(*BENGALURU, *random_point_near(*BENGALURU, 3.0, rng)) for _ in range(2000)]
    assert max(distances) <= 3.0 + 1e-9
    assert sum(d > 3.0 / math.sqrt(2) for d in distances) == pytest.approx(1000, abs=100)  # as many in the outer half of the area as in the inner
    norths = sum(random_point_near(*BENGALURU, 3.0, rng)[0] > BENGALURU[0] for _ in range(2000))
    assert norths == pytest.approx(1000, abs=100)


# ---------- a place, in whatever shape


@pytest.mark.parametrize(
    "value",
    [
        {"lat": 12.98, "lng": 77.61}, {"latitude": 12.98, "longitude": 77.61}, {"Lat": 12.98, "LON": 77.61}, {"y": 12.98, "x": 77.61},
        [12.98, 77.61], (12.98, 77.61), "12.98, 77.61", " 12.98 77.61 ", "12.98;77.61",
        {"type": "Point", "coordinates": [77.61, 12.98]}, {"type": "Point", "coordinates": [77.61, 12.98, 900]},
        {"address": "12 MG Road", "location": {"lat": 12.98, "lng": 77.61}}, {"geometry": {"type": "Point", "coordinates": [77.61, 12.98]}},
        {"type": "Point", "lat": 12.98, "lng": 77.61}, {"type": "home", "coordinates": [12.98, 77.61]}, {"coords": "12.98,77.61"}, {"gps": {"position": {"lat": 12.98, "lng": 77.61}}}, {"coordinates": [12.98, 77.61]},
    ],
)  # fmt: skip
def test_a_place_is_found(value):
    point = find_point(value, strict=True)
    assert (float(point["lat"]), float(point["lng"])) == (12.98, 77.61)


def test_a_latitude_of_more_than_ninety_is_a_longitude():
    assert find_point([151.2, -33.9]) == {"lat": -33.9, "lng": 151.2} and find_point([90.4, 23.8]) == {"lat": 23.8, "lng": 90.4}  # Sydney, Dhaka
    for possible in ([90, 100], [90, 77], [-90, 77]):  # so it stays as it was sent
        assert find_point(possible) == dict(zip(("lat", "lng"), possible, strict=True))
    assert find_point([120, 130]) == {"lat": 120, "lng": 130}  # neither can be: the validation refuses it


@pytest.mark.parametrize(
    "value",
    [
        {"lat": 12.98}, {"longitude": 77.61}, {"lat": 12.98, "lng": None}, [12.98], [12.98, 77.61, 3], "12.98", "12.98, 77.61, 3",
        {"type": "Point", "coordinates": [77.61]}, {"type": "Point", "coordinates": "here"}, {"location": {"lat": 12.98}}, {"location": [1, 2, 3]},
    ],
)  # fmt: skip
def test_a_broken_place_is_refused_and_not_ignored(value):
    assert find_point(value) is None
    with pytest.raises(NotAPlace):
        find_point(value, strict=True)


@pytest.mark.parametrize(
    "value",
    [
        None, 12.98, True, "12 MG Road", "", {}, {"delivery_window": [12, 14]}, {"metadata": {"range": [12.98, 77.61]}}, {"city": "Bengaluru"},
        {"type": "home", "label": "x"}, {"a": {"b": {"lat": 12.98, "lng": 77.61}}}, {"location": None}, {"location": {"geo": {"gps": {"point": {"loc": [12.98, 77.61]}}}}},
    ],
)  # fmt: skip
def test_what_is_not_a_place_is_not_taken_for_one(value):
    assert find_point(value, strict=True) is None


def test_the_words_of_an_address():
    assert find_text("  12 MG Road ") == "12 MG Road" and find_text("   ") is None and find_text(7) is None
    assert find_text({"line1": "12 MG Road", "city": "Bengaluru", "pin": "560001", "floor": 3, "location": "12.98,77.61", "type": "home"}) == "12 MG Road, Bengaluru"
    assert find_text({"gps_text": "12.98, 77.61", "note": "  "}) is None


def test_other_words_for_a_field():
    words = {"quantity": ("qty", "count"), "name": ("title",)}
    assert rename({"QTY": 2, "Title": "Dosa", "spicy": True}, words) == {"quantity": 2, "name": "Dosa", "spicy": True}
    assert rename({"quantity": 1, "qty": 9}, words) == {"quantity": 1, "qty": 9}  # its own name wins, and nothing gets lost
    assert rename({"count": 3, "qty": 2}, words) == {"quantity": 2, "count": 3}  # of two others the first in our list
    assert rename({"Quan_tity": 4}, words) == {"quantity": 4} and rename("Dosa", words) == "Dosa"
