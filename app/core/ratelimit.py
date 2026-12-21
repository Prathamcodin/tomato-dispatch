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

from app.core import keys
from app.core.config import settings
from app.core.errors import TooManyRequests
from app.core.redis import LuaScript, get_redis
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
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _subject(request: Request, by: str) -> str:
    if by == "user":
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else request.query_params.get("token")
        if token:
            try:
                return f"u:{decode_token(token).id}"
            except Exception:
                pass
    return f"ip:{client_ip(request)}"


def rate_limit(
    bucket: str, *, capacity: int, per_minute: float, by: Literal["user", "ip"] = "user"
) -> Callable[[Request, Response], Awaitable[None]]:
    rate = per_minute / 60.0

    async def dependency(request: Request, response: Response) -> None:
        if not settings.rate_limit_enabled:
            return
        subject = _subject(request, by)
        try:
            allowed, remaining, retry_ms = await _TOKEN_BUCKET(
                get_redis(), [keys.rate_limit(bucket, subject)], [capacity, rate, int(time.time() * 1000), 1]
            )
        except Exception:
            log.warning("rate limiter unavailable, allowing request", exc_info=True)
            return
        response.headers["X-RateLimit-Limit"] = str(capacity)
        response.headers["X-RateLimit-Remaining"] = str(max(0, int(float(remaining))))
        if not int(allowed):
            retry_after = max(1, math.ceil(int(retry_ms) / 1000))
            raise TooManyRequests(
                f"Too many requests. Try again in {retry_after} s.",
                code="RATE_LIMITED",
                details={"bucket": bucket, "limit_per_minute": per_minute, "retry_after_seconds": retry_after},
                headers={"Retry-After": str(retry_after), "X-RateLimit-Limit": str(capacity), "X-RateLimit-Remaining": "0"},
            )

    return dependency
