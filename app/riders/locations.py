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
from sqlalchemy.exc import SQLAlchemyError

from app.core import keys
from app.core.config import settings
from app.core.redis import LuaScript
from app.core.time import iso
from app.dispatch import queue
from app.dispatch.route import ACTIVE
from app.tracking.state import current_order_state, load_order_states, tracking_payload

# Who carries what is forgotten after a day without a ping or a repair (worker.reconcile_once puts back what is missing)
RIDER_ORDERS_KEPT_SECONDS = 86400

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
local prev = redis.call('HMGET', KEYS[3], 'lat', 'lng', 'ts', 'speed_kmh', 'moved_at', 'ride_kmh', 'anchor_lat', 'anchor_lng')
local speed = tonumber(prev[4]) or 0
local moved_at = tonumber(prev[5]) or now
-- Their speed while riding, learned from the usual one. Waiting at a restaurant or a red light does not count: it says
-- nothing about the ride ahead, and an average that includes it makes the ETA jump up whenever a rider sets off.
local ride = tonumber(prev[6]) or tonumber(ARGV[7])
if prev[1] and prev[3] then
  local dt = now - tonumber(prev[3])
  local dist = hav(tonumber(prev[1]), tonumber(prev[2]), lat, lng)
  if dt >= 1 and dt <= 120 then
    local observed = dist / dt * 3600
    if observed <= 150 then speed = 0.3 * observed + 0.7 * speed end
    if observed >= 5 and observed <= 150 then ride = 0.3 * observed + 0.7 * ride end
  end
end
-- Has the rider moved? Measured from where they last stood, not from the last ping: at 14 km/h a ping every 5 s is only
-- 20 m further on, and comparing each with the one before, a rider riding through town looked as if they stood still.
-- GPS jitter, on the other hand, never adds up: it stays within a few metres of the anchor.
local anchor_lat, anchor_lng = tonumber(prev[7]), tonumber(prev[8])
if not anchor_lat or not anchor_lng or hav(anchor_lat, anchor_lng, lat, lng) >= 0.03 then
  moved_at = now
  anchor_lat, anchor_lng = lat, lng
end
if ARGV[5] ~= '' then
  local reported = tonumber(ARGV[5])
  if reported and reported >= 0 and reported <= 150 then speed = 0.5 * reported + 0.5 * speed end
  if reported and reported >= 5 and reported <= 150 then ride = 0.5 * reported + 0.5 * ride end
end
local was_online = redis.call('ZSCORE', KEYS[2], rider)
if redis.call('SREM', KEYS[5], rider) == 1 then was_online = false end -- only placed there by the test hook
redis.call('GEOADD', KEYS[1], lng, lat, rider)
redis.call('ZADD', KEYS[2], now, rider)
redis.call('HSET', KEYS[3], 'lat', ARGV[3], 'lng', ARGV[2], 'ts', ARGV[4], 'speed_kmh', tostring(speed),
  'heading', ARGV[6], 'moved_at', tostring(moved_at), 'ride_kmh', tostring(ride),
  'anchor_lat', tostring(anchor_lat), 'anchor_lng', tostring(anchor_lng))
redis.call('EXPIRE', KEYS[3], 86400)
redis.call('EXPIRE', KEYS[4], 86400)
local came_online = 1
if was_online then came_online = 0 end
return {tostring(speed), tostring(moved_at), came_online, redis.call('SMEMBERS', KEYS[4]), tostring(ride)}
""")

# Riders whose last ping is older than the cutoff leave the GEO set (so dispatch cannot pick
# them) and the "seen" set. Atomic, and bounded per call.
_SWEEP_OFFLINE = LuaScript("""
local stale = redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', ARGV[1], 'LIMIT', 0, 500)
if #stale > 0 then
  redis.call('ZREM', KEYS[2], unpack(stale))
  redis.call('ZREM', KEYS[1], unpack(stale))
  redis.call('SREM', KEYS[3], unpack(stale))
end
return stale
""")

# These two answer with one piece of JSON, however many riders it is about. Given one by one, the client takes the values apart
# in Python, and can do nothing else meanwhile: with 1,000 riders in range that was 28 ms for every search, and now it is 6.
# But while a script runs, Redis does nothing else. So neither asks about every rider and lets everybody wait for that.
_NEARBY = LuaScript("""
return cjson.encode({
  redis.call('GEOSEARCH', KEYS[1], 'FROMLONLAT', ARGV[1], ARGV[2], 'BYRADIUS', ARGV[3], 'km', 'ASC', 'WITHDIST', 'WITHCOORD'),
  redis.call('ZRANGEBYSCORE', KEYS[2], '-inf', '(' .. ARGV[4]), -- who went quiet since the sweeper ran: hardly ever anybody
  redis.call('SMEMBERS', KEYS[3])
})
""")
_SOME_ONLINE = LuaScript("""
local page, online = redis.call('ZSCAN', KEYS[1], ARGV[1], 'COUNT', 500), {}
for i = 1, #page[2], 2 do
  local rider, seen = page[2][i], page[2][i + 1]
  if tonumber(seen) >= tonumber(ARGV[2]) then
    local at = redis.call('HMGET', string.format(ARGV[3], rider), 'lat', 'lng', 'speed_kmh')
    online[#online + 1] = {rider, at[1], at[2], at[3]}
  end
end
return {page[1], cjson.encode(online)}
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
    speed_raw, moved_raw, came_online, orders, ride_raw = await _PING(
        redis,
        [keys.RIDERS_GEO, keys.RIDERS_SEEN, keys.rider_location(rid), keys.rider_orders(rid), keys.RIDERS_AT_START],
        [
            rid,
            repr(float(lng)),
            repr(float(lat)),
            repr(now),
            "" if speed_kmh is None else repr(float(speed_kmh)),
            "" if heading is None else repr(float(heading)),
            repr(settings.default_speed_kmh),
        ],
    )
    result = PingResult(rid, lat, lng, now, float(speed_raw), bool(int(came_online)), list(orders or []))
    rider = {
        "id": rid,
        "lat": lat,
        "lng": lng,
        "speed_kmh": round(result.speed_kmh, 1),
        "ride_kmh": float(ride_raw),
        "heading": heading,
        "updated_at": None,
        "online": True,
        "moved_at": float(moved_raw),
    }
    if result.active_orders:
        await _fan_out(redis, rider, result.active_orders, now)
    if result.came_online:
        await queue.wake_rider(redis, rid)
    return result


async def _fan_out(redis: Redis, rider: dict, order_ids: list[str], now: float) -> None:
    rider["updated_at"] = iso(now)
    states = [s for s in await load_order_states(redis, order_ids) if s]
    if len(states) < len(order_ids):
        states += await _look_up(redis, rider["id"], set(order_ids) - {s["id"] for s in states})
    carried = [s for s in states if s["status"] in ACTIVE and s["rider_id"] == rider["id"]]
    rider["orders"] = carried
    async with redis.pipeline(transaction=False) as pipe:
        for state in carried:
            pipe.publish(keys.order_channel(state["id"]), json.dumps(tracking_payload("location", state, rider, now=now)))
        for state in states:
            if state not in carried:  # finished, or no longer theirs: stop following it
                pipe.srem(keys.rider_orders(rider["id"]), state["id"])
        await pipe.execute()


async def _look_up(redis: Redis, rider_id: str, order_ids: set[str]) -> list[dict]:
    """Orders of this rider that the cache has forgotten: most likely finished long ago, and the message that they are no longer
    theirs got lost. The database knows. Its answer goes into the cache, so it is asked once and not with every ping."""
    found = []
    for order_id in order_ids:
        try:
            state = await current_order_state(redis, uuid.UUID(order_id))
        except (SQLAlchemyError, OSError):  # the database is away: the ping counts, and the next one asks again
            return found
        if state:
            found.append(state)
        else:
            await redis.srem(keys.rider_orders(rider_id), order_id)
    return found


async def sweep_offline(redis: Redis, now: float | None = None) -> list[str]:
    cutoff = (now or time.time()) - settings.rider_offline_after_seconds
    stale = await _SWEEP_OFFLINE(redis, [keys.RIDERS_GEO, keys.RIDERS_SEEN, keys.RIDERS_AT_START], [repr(cutoff)])
    return list(stale or [])


async def place_at_start(redis: Redis, riders: list[tuple[uuid.UUID, float, float]]) -> None:
    """The test hook creates riders "near" a point. They are there and can be asked at once, so a test does not have to
    ping first; like everybody else they are offline after 60 s of silence. Riders who did ping are preferred."""
    now = time.time()
    async with redis.pipeline(transaction=False) as pipe:
        for rider_id, lat, lng in riders:
            rid = str(rider_id)
            pipe.zadd(keys.RIDERS_SEEN, {rid: now})  # first: whoever is on the map without this is never swept from it
            pipe.geoadd(keys.RIDERS_GEO, (lng, lat, rid))
            pipe.hset(keys.rider_location(rid), mapping={"lat": repr(lat), "lng": repr(lng), "ts": repr(now), "moved_at": repr(now)})
            pipe.expire(keys.rider_location(rid), 86400)
            pipe.sadd(keys.RIDERS_AT_START, rid)
        await pipe.execute()


@dataclass(frozen=True)
class NearbyRider:
    id: uuid.UUID
    distance_km: float
    lat: float
    lng: float
    at_start: bool = False  # placed there by the test hook, and silent so far


async def nearby_online_riders(redis: Redis, lat: float, lng: float, radius_km: float) -> list[NearbyRider]:
    """Every online rider within the radius, nearest first. There is no cap on purpose: the nearest ones may
    all be full, and cutting the list short would hide a free rider standing just behind them."""
    answer = await _NEARBY(
        redis,
        [keys.RIDERS_GEO, keys.RIDERS_SEEN, keys.RIDERS_AT_START],
        [repr(float(lng)), repr(float(lat)), repr(float(radius_km)), repr(_online_since())],
    )
    found, went_quiet, at_start = json.loads(answer)
    went_quiet, at_start = set(went_quiet), set(at_start)
    return [
        NearbyRider(uuid.UUID(rider), float(distance), float(point[1]), float(point[0]), rider in at_start)
        for rider, distance, point in found
        if rider not in went_quiet
    ]


async def everybody_online(redis: Redis) -> dict[str, dict[str, float]]:
    """Where every online rider is and how fast they go: what a map with all of them on it needs, and no more. A few hundred
    at a time, so that nobody else waits for long. (Whoever is there all the time is found, at least once: see ZSCAN.)"""
    online: dict[str, dict[str, float]] = {}
    cursor, since = "0", repr(_online_since())
    while True:
        cursor, found = await _SOME_ONLINE(redis, [keys.RIDERS_SEEN], [cursor, since, keys.rider_location("%s")])
        for rider, lat, lng, speed in json.loads(found):
            if lat:
                online[rider] = {"lat": float(lat), "lng": float(lng), "speed_kmh": round(float(speed or 0), 1)}
        if cursor == "0":
            return online


async def online_rider_count(redis: Redis) -> int:
    return int(await redis.zcount(keys.RIDERS_SEEN, _online_since(), "+inf"))


def _online_since() -> float:
    return time.time() - settings.rider_offline_after_seconds
