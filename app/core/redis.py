"""Shared Redis client (locations, dispatch queue, realtime fan-out, rate limits)."""

import hashlib
from collections.abc import Sequence
from typing import Any

import redis.asyncio as aioredis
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
    _client = aioredis.from_url(url or settings.redis_url, decode_responses=True, health_check_interval=30)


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
