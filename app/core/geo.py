"""Small geo helpers (great-circle distance, moving a point)."""

import math
import random

EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def offset_point(lat: float, lng: float, distance_km: float, bearing_deg: float) -> tuple[float, float]:
    d = distance_km / EARTH_RADIUS_KM
    b = math.radians(bearing_deg)
    p1, l1 = math.radians(lat), math.radians(lng)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return math.degrees(p2), (math.degrees(l2) + 540) % 360 - 180


def random_point_near(lat: float, lng: float, max_km: float, rng: random.Random | None = None) -> tuple[float, float]:
    rng = rng or random
    distance = max_km * math.sqrt(rng.random())  # uniform over the disc
    return offset_point(lat, lng, distance, rng.uniform(0, 360))


def bearing_deg(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lng2 - lng1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def move_towards(lat: float, lng: float, target_lat: float, target_lng: float, step_km: float) -> tuple[float, float, bool]:
    """Move up to step_km towards the target. Returns (lat, lng, arrived)."""
    remaining = haversine_km(lat, lng, target_lat, target_lng)
    if remaining <= step_km:
        return target_lat, target_lng, True
    new_lat, new_lng = offset_point(lat, lng, step_km, bearing_deg(lat, lng, target_lat, target_lng))
    return new_lat, new_lng, False
