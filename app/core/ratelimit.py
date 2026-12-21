"""Rate limiting: a token bucket per (bucket, user) kept in Redis and updated by one Lua script.

Each caller gets `capacity` tokens (the allowed burst) that refill at `per_minute`. Limits are
per user (the JWT subject), falling back to the client IP, so one heavy user cannot starve
others and a load test spread over many riders is not throttled as a whole. If Redis is
unavailable the limiter fails open: it never takes the API down with it.
"""

import logging
import math
import time
from collections.abc import Awaitable, Callable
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
if tokens >= cost then
  tokens = tokens - cost
  allowed = 1
else
  retry_ms = math.ceil((cost - tokens) / rate * 1000)
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('PEXPIRE', KEYS[1], math.ceil(capacity / rate * 1000) + 1000)
return {allowed, tostring(tokens), retry_ms}
""")


def client_ip(request: Request) -> str:
    """The caller's address. X-Forwarded-For is never used: anyone can send one with whatever they like."""
    if settings.client_ip_header and (address := request.headers.get(settings.client_ip_header)):
        return address
    return request.client.host if request.client else "unknown"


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


async def take_token(bucket: str, subject: str, *, capacity: int, per_minute: float) -> int | None:
    """Use one token and return how many are left (None if not limited). Raises 429 when there are none."""
    if not settings.rate_limit_enabled or redis_is_away():
        return None
    try:
        allowed, remaining, retry_ms = await _TOKEN_BUCKET(
            get_redis(), [keys.rate_limit(bucket, subject)], [capacity, per_minute / 60.0, int(time.time() * 1000), 1]
        )
    except (RedisError, OSError) as exc:
        note_redis_failure()
        log.warning("rate limiter unavailable, allowing requests: %s: %s", type(exc).__name__, exc)
        return None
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
