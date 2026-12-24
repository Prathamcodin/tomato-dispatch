"""How much longer than a handover and the ride itself do deliveries take around here, at the moment?

Until a rider has the order, nobody can work out when it will arrive: they have to accept, get to the restaurant, and they
may bring somebody else's food first. On a quiet afternoon all that takes a few minutes, and in a rush half an hour. So the
ETA does not guess, it asks what really happened: the median of the last 30 deliveries from the same neighbourhood, none of
them older than 45 minutes. The answer is saved with the order when it is placed, and again when the food is ready.

The ETA once always counted two minutes for this. In the test city (scripts/lab.py) that was wrong by 29 minutes on average
on a rush evening. This is wrong by 14, and nobody has to tune it: rain, traffic and holidays are in the numbers already.
"""

import math
import statistics
import time
from collections.abc import Iterable

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core import keys
from app.core.config import settings
from app.core.geo import haversine_km
from app.core.redis import note_redis_failure, redis_is_away
from app.core.time import to_epoch
from app.models import Order
from app.tracking.eta import ASSIGNMENT_ESTIMATE_SECONDS, HANDOVER_SECONDS, travel_seconds

LAST_DELIVERIES = 30
ENOUGH = 5
RECENT_SECONDS = 45 * 60
MOST_SECONDS = 60 * 60
NEIGHBOURHOOD_DEGREES = 0.05  # about 5.5 km


def _neighbourhood(fleet: str | None, lat: float, lng: float) -> str:
    """Test runs are a world of their own here as well (see Rider.fleet)."""
    return keys.usual_extra(fleet or "all", math.floor(lat / NEIGHBOURHOOD_DEGREES), math.floor(lng / NEIGHBOURHOOD_DEGREES))


def usual(extras: Iterable[float]) -> int:
    """The median, so one rider with a flat tyre changes nothing. Two minutes until we know better."""
    known = list(extras)
    if len(known) < ENOUGH:
        return ASSIGNMENT_ESTIMATE_SECONDS
    return round(min(max(statistics.median(known), ASSIGNMENT_ESTIMATE_SECONDS), MOST_SECONDS))


def extra_seconds(ready_at: float, delivered_at: float, distance_km: float) -> float:
    return delivered_at - ready_at - HANDOVER_SECONDS - travel_seconds(distance_km, settings.default_speed_kmh)


async def learn(redis: Redis, order: Order) -> None:
    """A delivery is over: remember how it went."""
    ready, delivered = to_epoch(order.ready_at), to_epoch(order.delivered_at)
    if ready is None or delivered is None:
        return
    extra = extra_seconds(ready, delivered, haversine_km(order.pickup_lat, order.pickup_lng, order.dropoff_lat, order.dropoff_lng))
    key = _neighbourhood(order.fleet, order.pickup_lat, order.pickup_lng)
    async with redis.pipeline(transaction=False) as pipe:
        pipe.lpush(key, f"{delivered:.0f} {extra:.0f}")
        pipe.ltrim(key, 0, LAST_DELIVERIES - 1)
        pipe.expire(key, RECENT_SECONDS)
        await pipe.execute()


async def usual_extra_seconds(redis: Redis, fleet: str | None, lat: float, lng: float) -> int:
    """Without Redis we know nothing, and that must not stop anybody from ordering."""
    if redis_is_away():
        return usual([])
    try:
        rows = await redis.lrange(_neighbourhood(fleet, lat, lng), 0, LAST_DELIVERIES - 1)
    except (RedisError, OSError):
        note_redis_failure()
        return usual([])
    now = time.time()
    return usual(float(extra) for at, extra in (row.split() for row in rows) if now - float(at) < RECENT_SECONDS)
