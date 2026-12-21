"""ETA model.

Travel time = straight-line distance x road factor (1.3) / speed. The speed is the rider's
own recent average from their pings (smoothed, clamped to 8-45 km/h), or 20 km/h when we
have no data. The ETA is recomputed on every location ping, so it moves as the rider moves.

Stages:
  awaiting_confirmation  PLACED: payment / restaurant confirmation still pending
  preparing              ACCEPTED: kitchen time left + finding a rider + the ride
  finding_rider          READY, no rider yet
  rider_to_restaurant    rider assigned: max(rider to restaurant, food left to cook) + handover + ride
  on_the_way             PICKED_UP: rider to customer (via any earlier drop of a batched order)
"""

import math
import time
from dataclasses import dataclass

from app.core.config import settings
from app.core.geo import haversine_km
from app.core.time import iso

HANDOVER_SECONDS = 90
ASSIGNMENT_ESTIMATE_SECONDS = 120
CONFIRMATION_ESTIMATE_SECONDS = 60
MIN_SPEED_KMH = 8.0
MAX_SPEED_KMH = 45.0

Point = tuple[float, float]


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


def travel_seconds(km: float, speed_kmh: float) -> float:
    return km * settings.road_factor / max(speed_kmh, MIN_SPEED_KMH) * 3600


def route_seconds(start: Point, stops: list[Point], speed_kmh: float) -> float:
    total, here = 0.0, start
    for stop in stops:
        total += travel_seconds(haversine_km(here[0], here[1], stop[0], stop[1]), speed_kmh)
        here = stop
    return total


def rider_speed(rider: dict | None) -> float:
    if rider:
        try:
            speed = float(rider.get("speed_kmh") or 0)
        except (TypeError, ValueError):
            speed = 0.0
        if speed >= MIN_SPEED_KMH:
            return min(speed, MAX_SPEED_KMH)
    return settings.default_speed_kmh


def prep_remaining_seconds(state: dict, now: float) -> float:
    status = state["status"]
    if status in ("READY", "PICKED_UP", "DELIVERED", "CANCELLED"):
        return 0.0
    prep = float(state.get("prep_minutes") or 15) * 60
    accepted_at = state.get("accepted_at")
    if status == "ACCEPTED" and accepted_at:
        # If the kitchen is already late, assume at least another minute.
        return max(60.0, float(accepted_at) + prep - now)
    return prep


def compute_eta(state: dict, rider: dict | None, now: float | None = None, via: list[Point] | None = None) -> Eta | None:
    """state: the cached order state; rider: last known rider location (or None)."""
    now = now if now is not None else time.time()
    status = state["status"]
    if status == "DELIVERED":
        return Eta(0, "delivered", now)
    if status == "CANCELLED":
        return None

    pickup = (float(state["pickup_lat"]), float(state["pickup_lng"]))
    drop = (float(state["dropoff_lat"]), float(state["dropoff_lng"]))
    ride = travel_seconds(haversine_km(*pickup, *drop), settings.default_speed_kmh)
    has_rider = bool(state.get("rider_id")) and rider is not None and rider.get("lat") is not None
    via = via or []

    if status == "PICKED_UP":
        if has_rider:
            here = (float(rider["lat"]), float(rider["lng"]))
            seconds = route_seconds(here, [*via, drop], rider_speed(rider))
        else:
            picked = float(state.get("picked_up_at") or now)
            seconds = max(60.0, ride - (now - picked))
        stage = "on_the_way"
    elif has_rider:
        here = (float(rider["lat"]), float(rider["lng"]))
        to_restaurant = route_seconds(here, [*via, pickup], rider_speed(rider))
        seconds = max(to_restaurant, prep_remaining_seconds(state, now)) + HANDOVER_SECONDS + ride
        stage = "rider_to_restaurant"
    elif status == "PLACED":
        seconds = CONFIRMATION_ESTIMATE_SECONDS + prep_remaining_seconds(state, now) + ASSIGNMENT_ESTIMATE_SECONDS
        seconds += HANDOVER_SECONDS + ride
        stage = "awaiting_confirmation"
    elif status == "ACCEPTED":
        seconds = prep_remaining_seconds(state, now) + ASSIGNMENT_ESTIMATE_SECONDS + HANDOVER_SECONDS + ride
        stage = "preparing"
    else:  # READY without a rider
        seconds = ASSIGNMENT_ESTIMATE_SECONDS + HANDOVER_SECONDS + ride
        stage = "finding_rider"

    seconds = max(0, int(round(seconds)))
    return Eta(seconds, stage, now + seconds)


def promised_seconds(pickup: Point, drop: Point, prep_minutes: int) -> int:
    """The delivery time we promise when the order is placed (used to decide if it is late)."""
    ride = travel_seconds(haversine_km(*pickup, *drop), settings.default_speed_kmh)
    buffer = 300
    return int(CONFIRMATION_ESTIMATE_SECONDS + prep_minutes * 60 + ASSIGNMENT_ESTIMATE_SECONDS + HANDOVER_SECONDS + ride + buffer)
