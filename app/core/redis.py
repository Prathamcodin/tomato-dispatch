"""Shared Redis client (locations, dispatch queue, realtime fan-out, rate limits)."""

import hashlib
import time
from collections.abc import Sequence
from typing import Any

import redis.asyncio as aioredis
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoScriptError

from app.core.config import settings


class LuaScript:
    """A Lua script run by SHA (EVALSHA), loaded on first use. Works with any client."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.sha = hashlib.sha1(source.encode()).hexdigest()

    async def __call__(self, redis: aioredis.Redis, keys: Sequence[str], args: Sequence[Any] = ()) -> Any:
        try:
            return await redis.evalsha(self.sha, len(keys), *keys, *args)
        except NoScriptError:
            return await redis.eval(self.source, len(keys), *keys, *args)


_client: aioredis.Redis | None = None


def init_redis(url: str | None = None) -> None:
    global _client
    pool = aioredis.BlockingConnectionPool.from_url(
        url or settings.redis_url,
        decode_responses=True,
        # When every connection is busy, a request waits briefly for one instead of failing.
        max_connections=settings.redis_max_connections,
        timeout=3,
        # A Redis that hangs must not hang us. (Longer than the 1 s the worker blocks for new jobs.)
        socket_connect_timeout=2,
        socket_timeout=2.5,
        health_check_interval=30,
        retry=Retry(ExponentialBackoff(cap=0.1, base=0.01), 1, supported_errors=(RedisConnectionError,)),
    )
    _client = aioredis.Redis.from_pool(pool)


def get_redis() -> aioredis.Redis:
    if _client is None:
        init_redis()
    assert _client is not None
    return _client


async def close_redis() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
    _client = None


# ---------- optional uses ----------
# Rate limits, live positions in a reply and work after a commit are nice to have: when Redis is away they are
# skipped, and for a few seconds after a failure nobody waits for it again.

SKIP_SECONDS = 3.0
_skip_until = 0.0


def redis_is_away() -> bool:
    return time.monotonic() < _skip_until


def note_redis_failure() -> None:
    global _skip_until
    _skip_until = time.monotonic() + SKIP_SECONDS
