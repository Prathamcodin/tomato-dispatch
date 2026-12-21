"""Tracking state in Redis and the realtime events built from it.

Each order's tracking state (status, pickup, drop, rider, timestamps) is cached under
order:{id}:track after every committed change. A location ping reads only Redis, computes
the ETA and publishes one event per order the rider carries. Postgres is never touched on
the hot ping path.
"""

import json
import time
import uuid
from typing import Any

from redis.asyncio import Redis

from app.core import keys
from app.core.config import settings
from app.core.geo import haversine_km
from app.core.redis import LuaScript
from app.core.time import iso, to_epoch
from app.models import Order
from app.tracking.eta import Eta, Point, compute_eta

TERMINAL = ("DELIVERED", "CANCELLED")

# Only write the cached state if it is newer than what is there (two quick transitions
# can finish their after-commit work out of order).
_SET_IF_NEWER = LuaScript("""
local current = redis.call('GET', KEYS[1])
if current then
  local ok, obj = pcall(cjson.decode, current)
  if ok and obj['v'] and tonumber(obj['v']) > tonumber(ARGV[2]) then return 0 end
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[3])
return 1
""")


def order_state(order: Order) -> dict[str, Any]:
    return {
        "id": str(order.id),
        "v": order.version,
        "status": order.status,
        "payment_status": order.payment_status,
        "customer_id": str(order.customer_id),
        "restaurant_id": str(order.restaurant_id),
        "rider_id": str(order.rider_id) if order.rider_id else None,
        "pickup_lat": order.pickup_lat,
        "pickup_lng": order.pickup_lng,
        "dropoff_lat": order.dropoff_lat,
        "dropoff_lng": order.dropoff_lng,
        "prep_minutes": order.prep_minutes,
        "created_at": to_epoch(order.created_at),
        "accepted_at": to_epoch(order.accepted_at),
        "ready_at": to_epoch(order.ready_at),
        "assigned_at": to_epoch(order.assigned_at),
        "picked_up_at": to_epoch(order.picked_up_at),
        "delivered_at": to_epoch(order.delivered_at),
        "promised_at": to_epoch(order.promised_at),
    }


async def save_order_state(redis: Redis, order: Order) -> dict[str, Any]:
    state = order_state(order)
    ttl = 6 * 3600 if order.status in TERMINAL else 3 * 24 * 3600
    await _SET_IF_NEWER(redis, [keys.order_track(order.id)], [json.dumps(state), state["v"], ttl])
    return state


async def load_order_state(redis: Redis, order_id: object) -> dict[str, Any] | None:
    raw = await redis.get(keys.order_track(order_id))
    return json.loads(raw) if raw else None


async def load_order_states(redis: Redis, order_ids: list[str]) -> list[dict[str, Any] | None]:
    if not order_ids:
        return []
    raws = await redis.mget([keys.order_track(oid) for oid in order_ids])
    return [json.loads(raw) if raw else None for raw in raws]


def _rider_from_hash(rider_id: str, data: dict[str, str], seen: float | None, now: float) -> dict[str, Any] | None:
    if not data or "lat" not in data:
        return None
    ts = float(data.get("ts") or 0)
    last = seen if seen is not None else ts
    return {
        "id": rider_id,
        "lat": float(data["lat"]),
        "lng": float(data["lng"]),
        "speed_kmh": round(float(data.get("speed_kmh") or 0), 1),
        "heading": float(data["heading"]) if data.get("heading") else None,
        "updated_at": iso(ts) if ts else None,
        "seconds_since_ping": round(now - ts, 1) if ts else None,
        "moved_at": float(data["moved_at"]) if data.get("moved_at") else None,
        "online": bool(seen is not None and last >= now - settings.rider_offline_after_seconds),
    }


async def get_rider_location(redis: Redis, rider_id: object) -> dict[str, Any] | None:
    rid = str(rider_id)
    async with redis.pipeline(transaction=False) as pipe:
        pipe.hgetall(keys.rider_location(rid))
        pipe.zscore(keys.RIDERS_SEEN, rid)
        data, seen = await pipe.execute()
    return _rider_from_hash(rid, data, seen, time.time())


def public_rider(rider: dict[str, Any] | None) -> dict[str, Any] | None:
    if not rider:
        return None
    return {k: rider[k] for k in ("id", "lat", "lng", "speed_kmh", "heading", "updated_at", "online") if k in rider}


def batched_via(state: dict[str, Any], others: list[dict[str, Any]], rider: dict[str, Any] | None) -> list[Point]:
    """For a rider carrying two orders: drops that come before this order's drop."""
    if not rider or state["status"] != "PICKED_UP":
        return []
    here = (float(rider["lat"]), float(rider["lng"]))
    mine = haversine_km(*here, float(state["dropoff_lat"]), float(state["dropoff_lng"]))
    via = []
    for other in others:
        if other.get("id") == state["id"] or other.get("status") != "PICKED_UP":
            continue
        point = (float(other["dropoff_lat"]), float(other["dropoff_lng"]))
        if haversine_km(*here, *point) < mine:
            via.append(point)
    return via


def tracking_payload(
    kind: str,
    state: dict[str, Any],
    rider: dict[str, Any] | None,
    *,
    now: float | None = None,
    via: list[Point] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = now if now is not None else time.time()
    eta: Eta | None = compute_eta(state, rider if state.get("rider_id") else None, now, via)
    shown_rider = public_rider(rider) if state.get("rider_id") else None
    payload: dict[str, Any] = {
        "type": kind,
        "order_id": state["id"],
        "status": state["status"],
        "rider": shown_rider,
        "location": {"lat": shown_rider["lat"], "lng": shown_rider["lng"]} if shown_rider else None,
        "eta": eta.as_dict() if eta else None,
        "eta_seconds": eta.seconds if eta else None,
        "eta_minutes": eta.minutes if eta else None,
        "ts": iso(now),
    }
    if extra:
        payload.update(extra)
    return payload


async def publish_order_event(
    redis: Redis,
    order_id: object,
    kind: str,
    *,
    state: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    state = state or await load_order_state(redis, order_id)
    if not state:
        return None
    rider = await get_rider_location(redis, state["rider_id"]) if state.get("rider_id") else None
    payload = tracking_payload(kind, state, rider, extra=extra)
    await redis.publish(keys.order_channel(order_id), json.dumps(payload))
    return payload


async def publish_rider_event(redis: Redis, rider_id: object, payload: dict[str, Any]) -> None:
    payload = {"ts": iso(time.time()), **payload}
    await redis.publish(keys.rider_channel(rider_id), json.dumps(payload, default=str))


async def publish_ops_event(redis: Redis, payload: dict[str, Any]) -> None:
    payload = {"ts": iso(time.time()), **payload}
    await redis.publish(keys.OPS_CHANNEL, json.dumps(payload, default=str))


def as_uuid(value: object) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
