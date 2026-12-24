"""The route planner and the scoring built on it. Pure functions: no database, no Redis."""

import pytest

from app.dispatch.route import plan_route, trip_for
from app.dispatch.scoring import Surge, rank, score_candidate

CALM = Surge("normal", 1, 1)
KM = 1 / 111.2  # one kilometre of latitude


def order(name: str, pickup: float, drop: float, status: str = "READY", accepted: float | None = 1.0) -> dict:
    """Everything on one north-south road; positions are kilometres."""
    return {"id": name, "status": status, "assigned_at": accepted,
            "pickup_lat": pickup * KM, "pickup_lng": 0.0, "dropoff_lat": drop * KM, "dropoff_lng": 0.0}


def stops(here: float, *orders: dict) -> list[str]:
    return [f"{s.kind} {s.order_id}" for s in plan_route((here * KM, 0.0), list(orders))]


def test_one_order_is_collected_then_delivered():
    assert stops(0, order("a", 1, 5)) == ["pickup a", "drop a"]
    assert stops(0, order("a", 1, 5, "PICKED_UP")) == ["drop a"]


def test_orders_on_the_same_road_travel_together():
    assert stops(0, order("a", 1, 8), order("b", 2, 6, accepted=2)) == ["pickup a", "pickup b", "drop b", "drop a"]


def test_a_second_order_the_other_way_waits_until_the_first_is_delivered():
    first, second = order("a", 0, 5, "PICKED_UP"), order("b", -2, -4, accepted=2)
    assert stops(0, first, second) == ["drop a", "pickup b", "drop b"]


def test_a_newer_order_never_overtakes_the_older_one_even_when_already_in_the_bag():
    older, newer = order("a", -4, -6), order("b", 0, 6, "PICKED_UP", accepted=2)
    assert stops(0, older, newer) == ["pickup a", "drop a", "drop b"]


def test_a_second_order_delays_the_first_customer_by_at_most_a_kilometre_per_stop():
    alone = trip_for((0.0, 0.0), [], order("a", 1, 5)).km_to_drop
    for pickup in range(-3, 9):
        for drop in range(-3, 9):
            total, here = 0.0, (0.0, 0.0)
            for stop in plan_route((0.0, 0.0), [order("a", 1, 5), order("b", pickup, drop, accepted=2)]):
                total += abs(stop.point[0] - here[0]) / KM
                here = stop.point
                if (stop.kind, stop.order_id) == ("drop", "a"):
                    break
            assert total <= alone + 2.01, (pickup, drop)


@pytest.mark.parametrize(("aside", "first"), [(0.0, "pickup b"), (0.8, "pickup b"), (1.5, "drop a")])
def test_a_stop_beside_the_road_is_made_first_if_it_adds_at_most_a_kilometre(aside, first):
    """They ride 3 km north with a's food. Half way, b's kitchen is so many kilometres to the east: 0.4 km more, or 1.2."""
    beside = {**order("b", 1.5, 9, accepted=2), "pickup_lng": aside * KM}
    assert stops(0, order("a", 0, 3, "PICKED_UP"), beside)[0] == first


def test_an_idle_rider_scores_their_distance_and_a_busy_one_their_detour():
    new = order("n", 1, 2)
    assert score_candidate("r", (0.0, 0.0), 1.0, [], new, CALM).score == 1.0
    # Carrying food 5 km north first: 5 km there, 4 back to the kitchen, plus a stop.
    busy = score_candidate("r", (0.0, 0.0), 1.0, [order("a", 0, 5, "PICKED_UP")], order("n", -1, -2), CALM)
    assert 10.9 < busy.score < 11.6 and not busy.batched


def test_same_kitchen_same_direction_is_a_batch_and_pressure_makes_it_more_attractive():
    carried, new = [order("a", 1, 5)], order("n", 1, 5.5)
    calm = score_candidate("r", (0.0, 0.0), 1.0, carried, new, CALM)
    surge = score_candidate("r", (0.0, 0.0), 1.0, carried, new, Surge("surge", 9, 3))
    assert calm.batched and calm.batch_with == "a" and surge.score == calm.score - 2.0


def test_waiting_makes_an_order_closer_but_does_not_let_it_grab_any_rider():
    assert rank(0.2, 0) < rank(6.0, 10 * 60)  # new and next door beats six kilometres away, even after ten minutes
    assert rank(6.0, 30 * 60) < rank(0.2, 0)  # but nobody new can overtake for ever
    assert rank(1.0, 10 * 60) < rank(1.0, 0)  # and at the same distance, whoever waited longer goes first
