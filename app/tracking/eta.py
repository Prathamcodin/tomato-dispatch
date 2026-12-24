"""ETA model.

Travel time = straight-line distance x road factor (1.3) / speed. The speed is the rider's
own average while riding, from their pings (smoothed, clamped to 8-45 km/h), and 20 km/h until
we know it. The ETA is recomputed on every location ping, so it moves as the rider moves.

A rider with two orders follows one plan (app/dispatch/route.py), and each customer's ETA counts every stop
that comes before their own door. Reading an order and following it live use the same calculation.

Stages:
  awaiting_confirmation  PLACED: payment / restaurant confirmation still pending
  preparing              ACCEPTED: kitchen time left + what it usually takes to get a rider there + the ride
  finding_rider          READY, no rider yet: the same without the kitchen
  rider_to_restaurant    rider assigned: their stops up to this delivery, with a handover at each one
  on_the_way             PICKED_UP: the same, starting from where the rider is now

What it usually takes comes with the order, from the last deliveries around there (app/tracking/usual.py).
"""

import math
import time
from dataclasses import dataclass

from app.core.config import settings
from app.core.geo import haversine_km
from app.core.time import iso
from app.dispatch.route import ACTIVE, Point, km, plan_route

HANDOVER_SECONDS = 90
ASSIGNMENT_ESTIMATE_SECONDS = 120  # until we know what is usual around here
CONFIRMATION_ESTIMATE_SECONDS = 60
MIN_SPEED_KMH = 8.0
MAX_SPEED_KMH = 45.0


@dataclass(frozen=True)
class Eta:
    seconds: int
    stage: str
    at: float

    @property
    def minutes(self) -> int:
        return math.ceil(self.seconds / 60) if self.seconds > 0 else 0

    def as_dict(self) -> dict:
        return {"seconds": self.seconds, "minutes": self.minutes, "at": iso(self.at), "stage": self.stage}


def travel_seconds(distance_km: float, speed_kmh: float) -> float:
    return distance_km * settings.road_factor / max(speed_kmh, MIN_SPEED_KMH) * 3600


def rider_speed(rider: dict | None) -> float:
    if rider and rider.get("ride_kmh"):
        return min(max(rider["ride_kmh"], MIN_SPEED_KMH), MAX_SPEED_KMH)
    if rider:
        try:
            speed = float(rider.get("speed_kmh") or 0)
        except (TypeError, ValueError):
            speed = 0.0
        if speed >= MIN_SPEED_KMH:
            return min(speed, MAX_SPEED_KMH)
    return settings.default_speed_kmh


def prep_remaining_seconds(state: dict, now: float) -> float:
    """Until the food is ready, for an order that is not."""
    prep = float(state.get("prep_minutes") or 15) * 60
    if state["status"] == "ACCEPTED" and state.get("accepted_at"):
        return max(60.0, float(state["accepted_at"]) + prep - now)  # if the kitchen is late already, at least another minute
    return prep


def seconds_until_delivered(state: dict, rider: dict) -> float:
    """Follow the rider's planned stops until this order's door."""
    others = [o for o in rider.get("orders") or () if o["id"] != state["id"] and o["status"] in ACTIVE]
    here = (float(rider["lat"]), float(rider["lng"]))
    speed, total = rider_speed(rider), 0.0  # their measured speed for this leg, the city average after it
    for stop in plan_route(here, [state, *others]):
        total += travel_seconds(km(here, stop.point), speed)
        if stop.order_id == state["id"] and stop.kind == "drop":
            break
        total += HANDOVER_SECONDS
        here, speed = stop.point, settings.default_speed_kmh
    return total


def compute_eta(state: dict, rider: dict | None, now: float | None = None) -> Eta | None:
    """state: the cached order state; rider: their last known position and orders (or None)."""
    now = now if now is not None else time.time()
    status = state["status"]
    if status == "DELIVERED":
        return Eta(0, "delivered", now)
    if status == "CANCELLED":
        return None

    pickup = (float(state["pickup_lat"]), float(state["pickup_lng"]))
    drop = (float(state["dropoff_lat"]), float(state["dropoff_lng"]))
    ride = travel_seconds(haversine_km(*pickup, *drop), settings.default_speed_kmh)
    located = rider if state.get("rider_id") and rider and rider.get("lat") is not None else None
    usual = state.get("usual_extra") or ASSIGNMENT_ESTIMATE_SECONDS

    if status == "PICKED_UP":
        if located:
            seconds = seconds_until_delivered(state, located)
        else:
            picked = float(state.get("picked_up_at") or now)
            seconds = max(60.0, ride - (now - picked))
        stage = "on_the_way"
    elif located and status == "READY":
        seconds = seconds_until_delivered(state, located)
        stage = "rider_to_restaurant"
    elif status == "PLACED":
        seconds = CONFIRMATION_ESTIMATE_SECONDS + prep_remaining_seconds(state, now) + usual + HANDOVER_SECONDS + ride
        stage = "awaiting_confirmation"
    elif status == "ACCEPTED":
        seconds = prep_remaining_seconds(state, now) + usual + HANDOVER_SECONDS + ride
        stage = "preparing"
    else:  # READY, and either no rider yet or we do not know where they are
        seconds = usual + HANDOVER_SECONDS + ride
        stage = "rider_to_restaurant" if state.get("rider_id") else "finding_rider"

    seconds = max(0, int(round(seconds)))
    return Eta(seconds, stage, now + seconds)


def promised_seconds(pickup: Point, drop: Point, prep_minutes: int, usual_extra: int = ASSIGNMENT_ESTIMATE_SECONDS) -> int:
    """The delivery time we promise when the order is placed (used to decide if it is late). In a rush it is longer: better
    to say so before somebody orders than to be sorry afterwards."""
    ride = travel_seconds(haversine_km(*pickup, *drop), settings.default_speed_kmh)
    buffer = 300
    return int(CONFIRMATION_ESTIMATE_SECONDS + prep_minutes * 60 + usual_extra + HANDOVER_SECONDS + ride + buffer)
