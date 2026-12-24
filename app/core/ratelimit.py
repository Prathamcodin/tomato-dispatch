"""Rate limiting: a token bucket per (bucket, user) kept in Redis and updated by one Lua script.

Each caller gets `capacity` tokens (the allowed burst) that refill at `per_minute`. Limits are
per user (the JWT subject), falling back to the client IP, so one heavy user cannot starve
others and a load test spread over many riders is not throttled as a whole. If Redis is
unavailable, each process counts in its own memory instead (looser, but the limits still hold),
and the limiter never takes the API down with it.
"""

import logging
import math
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from ipaddress import AddressValueError, IPv6Address
from typing import Literal

from fastapi import Request, Response
from redis.exceptions import RedisError

from app.core import keys
from app.core.config import settings
from app.core.errors import AppError, TooManyRequests
from app.core.redis import LuaScript, get_redis, note_redis_failure, redis_is_away
from app.core.security import decode_token

log = logging.getLogger("tomato.ratelimit")

_TOKEN_BUCKET = LuaScript("""
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local cost = tonumber(ARGV[4])
local need = tonumber(ARGV[5]) or cost  -- what must be there: cost 0 with need 1 only looks, and takes nothing
local state = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(state[1])
local ts = tonumber(state[2])
if tokens == nil then
  tokens = capacity
  ts = now
end
tokens = math.min(capacity, tokens + math.max(0, now - ts) / 1000 * rate)
local allowed = 0
local retry_ms = 0
if tokens >= need then
  tokens = tokens - cost
  allowed = 1
else
  retry_ms = math.ceil((need - tokens) / rate * 1000)
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('PEXPIRE', KEYS[1], math.ceil(capacity / rate * 1000) + 1000)
return {allowed, tostring(tokens), retry_ms}
""")


def client_ip(request: Request) -> str:
    """The caller's address. X-Forwarded-For is never used: anyone can send one with whatever they like.

    Of an IPv6 address only the first half, the network. Every home has one to itself, with 2^64 addresses to choose from:
    if each of them were a new caller, no limit would ever be reached."""
    address = request.headers.get(settings.client_ip_header) if settings.client_ip_header else None
    address = address or (request.client.host if request.client else "unknown")
    try:
        ip = IPv6Address(address)
    except AddressValueError:  # IPv4
        return address
    return str(ip.ipv4_mapped or IPv6Address(int(ip) >> 64 << 64))


def _subject(request: Request, by: str) -> str:
    if by == "user":
        auth = request.headers.get("authorization", "")
        query = request.query_params  # event streams may carry the token there
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else query.get("token") or query.get("access_token")
        if token:
            try:
                return f"u:{decode_token(token).id}"
            except AppError:
                pass
    return f"ip:{client_ip(request)}"


class _LocalBuckets:
    """The same token buckets in this process's memory, for while Redis is away. Each process counts on its own, so the
    limits are looser (times the number of processes), but they hold: logins and paid AI calls are not free for all just
    because Redis is down. The oldest buckets are dropped beyond 20,000, so memory stays bounded."""

    MAX = 20_000

    def __init__(self) -> None:
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def take(self, key: str, capacity: int, rate_per_ms: float, cost: int, need: int) -> tuple[int, float, int]:
        now = time.time() * 1000
        tokens, ts = self._buckets.pop(key, (float(capacity), now))
        tokens = min(capacity, tokens + max(0.0, now - ts) * rate_per_ms)
        if tokens >= need:
            tokens -= cost
            allowed, retry_ms = 1, 0
        else:
            allowed, retry_ms = 0, math.ceil((need - tokens) / rate_per_ms)
        self._buckets[key] = (tokens, now)
        while len(self._buckets) > self.MAX:
            self._buckets.popitem(last=False)
        return allowed, tokens, retry_ms


_local = _LocalBuckets()


async def take_token(bucket: str, subject: str, *, capacity: int, per_minute: float, only_look: bool = False) -> int | None:
    """Use one token and return how many are left (None if not limited). Raises 429 when there are none.
    only_look: raise the same 429 if there are none, but take nothing (to count only some outcomes, see auth.login).
    While Redis is away, the buckets of this process are used instead (_LocalBuckets)."""
    if not settings.rate_limit_enabled:
        return None
    key, cost = keys.rate_limit(bucket, subject), 0 if only_look else 1
    allowed = None
    if not redis_is_away():
        try:
            allowed, remaining, retry_ms = await _TOKEN_BUCKET(
                get_redis(), [key], [capacity, per_minute / 60.0, int(time.time() * 1000), cost, 1]
            )
        except (RedisError, OSError) as exc:
            note_redis_failure()
            log.warning("rate limiter: Redis unavailable, counting in this process: %s: %s", type(exc).__name__, exc)
    if allowed is None:
        allowed, remaining, retry_ms = _local.take(key, capacity, per_minute / 60_000.0, cost, 1)
    if not int(allowed):
        retry_after = max(1, math.ceil(int(retry_ms) / 1000))
        raise TooManyRequests(
            f"Too many requests. Try again in {retry_after} s.",
            code="RATE_LIMITED",
            details={"bucket": bucket, "limit_per_minute": per_minute, "retry_after_seconds": retry_after},
            headers={"Retry-After": str(retry_after), "X-RateLimit-Limit": str(capacity), "X-RateLimit-Remaining": "0"},
        )
    return max(0, int(float(remaining)))


def rate_limit(
    bucket: str, *, capacity: int, per_minute: float, by: Literal["user", "ip"] = "user"
) -> Callable[[Request, Response], Awaitable[None]]:
    async def dependency(request: Request, response: Response) -> None:
        left = await take_token(bucket, _subject(request, by), capacity=capacity, per_minute=per_minute)
        if left is not None:
            response.headers["X-RateLimit-Limit"] = str(capacity)
            response.headers["X-RateLimit-Remaining"] = str(left)

    return dependency
