"""The stops a rider will make, in order.

Dispatch, ETAs, live tracking and the rider app all use this one plan, so they cannot disagree.

The rule: the order accepted first leads until it is delivered. Another pickup or drop goes first only if it
is on the way, meaning it adds at most 1 km. So two orders on one route travel together, and taking a second
order never makes the first customer wait much longer.
"""

import math
from dataclasses import dataclass

from app.core.geo import haversine_km

Point = tuple[float, float]

ON_THE_WAY_KM = 1.0
ACTIVE = ("READY", "PICKED_UP")


@dataclass(frozen=True)
class Stop:
    order_id: str
    kind: str  # "pickup" or "drop"
    point: Point


def km(a: Point, b: Point) -> float:
    return haversine_km(a[0], a[1], b[0], b[1])


def pickup_of(order: dict) -> Point:
    return float(order["pickup_lat"]), float(order["pickup_lng"])


def drop_of(order: dict) -> Point:
    return float(order["dropoff_lat"]), float(order["dropoff_lng"])


def plan_route(here: Point, orders: list[dict]) -> list[Stop]:
    """orders: order states (id, status, pickup_*, dropoff_*, assigned_at). READY means still to collect."""
    collected = {o["id"]: o["status"] == "PICKED_UP" for o in orders}
    left = sorted(orders, key=lambda o: o.get("assigned_at") or math.inf)

    def next_stop(order: dict) -> Stop:
        if collected[order["id"]]:
            return Stop(order["id"], "drop", drop_of(order))
        return Stop(order["id"], "pickup", pickup_of(order))

    stops: list[Stop] = []
    while left:
        lead = left[0]
        stop = goal = next_stop(lead)
        straight = km(here, goal.point)
        smallest = ON_THE_WAY_KM
        for other in left:
            if other is lead:
                continue
            candidate = next_stop(other)
            added = km(here, candidate.point) + km(candidate.point, goal.point) - straight
            if added <= smallest:
                stop, smallest = candidate, added
        stops.append(stop)
        here = stop.point
        if stop.kind == "pickup":
            collected[stop.order_id] = True
        else:
            left = [o for o in left if o["id"] != stop.order_id]
    return stops


@dataclass(frozen=True)
class Trip:
    """What taking one more order would look like for a rider."""

    km_to_drop: float  # how far they ride before this order is delivered
    stops_before: int  # stops for other orders on the way
    shares_bag_with: str | None  # another order carried at the same time, if any


def trip_for(here: Point, carried: list[dict], order: dict) -> Trip:
    stops = plan_route(here, [*carried, {**order, "status": "READY", "assigned_at": None}])
    mine = {s.kind: i for i, s in enumerate(stops) if s.order_id == order["id"]}
    total, position = 0.0, here
    for stop in stops[: mine["drop"] + 1]:
        total += km(position, stop.point)
        position = stop.point
    shared = None
    for other in carried:
        theirs = {s.kind: i for i, s in enumerate(stops) if s.order_id == other["id"]}
        if theirs.get("pickup", -1) < mine["drop"] and mine["pickup"] < theirs["drop"]:
            shared = other["id"]
            break
    return Trip(total, mine["drop"] - 1, shared)
