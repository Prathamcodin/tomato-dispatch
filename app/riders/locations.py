"""Rider location pings (every ~5 s per rider) and offline detection.

One ping = one Lua script call in Redis that, atomically:
  GEOADD riders:geo           (position, used by GEOSEARCH for nearest riders)
  ZADD   riders:seen          (last ping time, used for the 60-second offline rule)
  HSET   rider:{id}:loc       (lat, lng, smoothed speed, heading, when it last moved)
  SMEMBERS rider:{id}:orders  (orders to push the new position to)
Then one PUBLISH per order the rider carries, with a fresh ETA. No Postgres write at all.
"""

import json
import time
import uuid
from dataclasses import dataclass, field

from redis.asyncio import Redis

from app.core import keys
from app.core.config import settings
from app.core.redis import LuaScript
from app.core.time import iso
from app.dispatch import queue
from app.dispatch.route import ACTIVE
from app.tracking.state import load_order_states, publish_ops_event, tracking_payload

_PING = LuaScript("""
local function hav(lat1, lng1, lat2, lng2)
  local p1 = math.rad(lat1)
  local p2 = math.rad(lat2)
  local dp = p2 - p1
  local dl = math.rad(lng2 - lng1)
  local a = math.sin(dp / 2) ^ 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ^ 2
  return 2 * 6371.0088 * math.asin(math.min(1, math.sqrt(a)))
end
local rider = ARGV[1]
local lng = tonumber(ARGV[2])
local lat = tonumber(ARGV[3])
local now = tonumber(ARGV[4])
local prev = redis.call('HMGET', KEYS[3], 'lat', 'lng', 'ts', 'speed_kmh', 'moved_at')
local speed = tonumber(prev[4]) or 0
local moved_at = tonumber(prev[5]) or now
if prev[1] and prev[3] then
  local dt = now - tonumber(prev[3])
  local dist = hav(tonumber(prev[1]), tonumber(prev[2]), lat, lng)
  if dt >= 1 and dt <= 120 then
    local observed = dist / dt * 3600
    if observed <= 150 then speed = 0.3 * observed + 0.7 * speed end
  end
  if dist >= 0.03 then moved_at = now end
else
  moved_at = now
end
if ARGV[5] ~= '' then
  local reported = tonumber(ARGV[5])
  if reported and reported >= 0 and reported <= 150 then speed = 0.5 * reported + 0.5 * speed end
end
local was_online = redis.call('ZSCORE', KEYS[2], rider)
redis.call('GEOADD', KEYS[1], lng, lat, rider)
redis.call('ZADD', KEYS[2], now, rider)
redis.call('HSET', KEYS[3], 'lat', ARGV[3], 'lng', ARGV[2], 'ts', ARGV[4], 'speed_kmh', tostring(speed),
  'heading', ARGV[6], 'moved_at', tostring(moved_at))
redis.call('EXPIRE', KEYS[3], 86400)
local came_online = 1
if was_online then came_online = 0 end
return {tostring(speed), tostring(moved_at), came_online, redis.call('SMEMBERS', KEYS[4])}
""")

# Riders whose last ping is older than the cutoff leave the GEO set (so dispatch cannot pick
# them) and the "seen" set. Atomic, and bounded per call.
_SWEEP_OFFLINE = LuaScript("""
local stale = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', ARGV[1], 'LIMIT', 0, 500)
if #stale > 0 then
  redis.call('ZREM', KEYS[2], unpack(stale))
  redis.call('ZREM', KEYS[1], unpack(stale))
end
return stale
""")


@dataclass
class PingResult:
    rider_id: str
    lat: float
    lng: float
    ts: float
    speed_kmh: float
    came_online: bool
    active_orders: list[str] = field(default_factory=list)


async def record_ping(
    redis: Redis,
    rider_id: uuid.UUID,
    lat: float,
    lng: float,
    speed_kmh: float | None = None,
    heading: float | None = None,
) -> PingResult:
    now = time.time()
    rid = str(rider_id)
    speed_raw, moved_raw, came_online, orders = await _PING(
        redis,
        [keys.RIDERS_GEO, keys.RIDERS_SEEN, keys.rider_location(rid), keys.rider_orders(rid)],
        [
            rid,
            repr(float(lng)),
            repr(float(lat)),
            repr(now),
            "" if speed_kmh is None else repr(float(speed_kmh)),
            "" if heading is None else repr(float(heading)),
        ],
    )
    result = PingResult(rid, lat, lng, now, float(speed_raw), bool(int(came_online)), list(orders or []))
    rider = {
        "id": rid,
        "lat": lat,
        "lng": lng,
        "speed_kmh": round(result.speed_kmh, 1),
        "heading": heading,
        "updated_at": None,
        "online": True,
        "moved_at": float(moved_raw),
    }
    if result.active_orders:
        await _fan_out(redis, rider, result.active_orders, now)
    if result.came_online:
        await queue.wake_rider(redis, rid, "came_online")
        await publish_ops_event(redis, {"type": "rider_online", "rider_id": rid, "lat": lat, "lng": lng})
    return result


async def _fan_out(redis: Redis, rider: dict, order_ids: list[str], now: float) -> None:
    rider["updated_at"] = iso(now)
    states = [s for s in await load_order_states(redis, order_ids) if s]
    carried = [s for s in states if s["status"] in ACTIVE and s["rider_id"] == rider["id"]]
    rider["orders"] = carried
    async with redis.pipeline(transaction=False) as pipe:
        for state in carried:
            pipe.publish(keys.order_channel(state["id"]), json.dumps(tracking_payload("location", state, rider, now=now)))
        for state in states:
            if state not in carried:  # finished, or no longer theirs: stop following it
                pipe.srem(keys.rider_orders(rider["id"]), state["id"])
        await pipe.execute()


async def sweep_offline(redis: Redis, now: float | None = None) -> list[str]:
    cutoff = (now or time.time()) - settings.rider_offline_after_seconds
    stale = await _SWEEP_OFFLINE(redis, [keys.RIDERS_GEO, keys.RIDERS_SEEN], [repr(cutoff)])
    return list(stale or [])


@dataclass(frozen=True)
class NearbyRider:
    id: uuid.UUID
    distance_km: float
    lat: float
    lng: float


async def nearby_online_riders(redis: Redis, lat: float, lng: float, radius_km: float) -> list[NearbyRider]:
    """Every online rider within the radius, nearest first. There is no cap on purpose: the nearest ones may
    all be full, and cutting the list short would hide a free rider standing just behind them."""
    found = await redis.geosearch(
        keys.RIDERS_GEO,
        longitude=lng,
        latitude=lat,
        radius=radius_km,
        unit="km",
        sort="ASC",
        withdist=True,
        withcoord=True,
    )
    if not found:
        return []
    seen_at = await redis.zmscore(keys.RIDERS_SEEN, [member for member, _, _ in found])
    cutoff = time.time() - settings.rider_offline_after_seconds
    # Double-check freshness: the sweeper may not have run since a rider went quiet.
    return [
        NearbyRider(uuid.UUID(member), float(distance), float(point[1]), float(point[0]))
        for (member, distance, point), seen in zip(found, seen_at, strict=True)
        if seen is not None and seen >= cutoff
    ]


async def online_rider_count(redis: Redis) -> int:
    cutoff = time.time() - settings.rider_offline_after_seconds
    return int(await redis.zcount(keys.RIDERS_SEEN, cutoff, "+inf"))
