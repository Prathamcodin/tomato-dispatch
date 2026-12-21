"""Realtime gateway fan-out.

Each API process holds exactly one Redis pattern subscription (rt:*) and hands messages to
in-memory queues of the SSE connections it serves. So 10,000 open tracking streams cost one
Redis connection per process, not 10,000.
"""

import asyncio
import contextlib
import logging
from collections import defaultdict

from redis.asyncio import Redis

from app.core import keys

log = logging.getLogger("tomato.realtime")


class RealtimeHub:
    def __init__(self) -> None:
        self._queues: dict[str, set[asyncio.Queue[str]]] = defaultdict(set)
        self._task: asyncio.Task | None = None
        self._redis: Redis | None = None
        self._ready = asyncio.Event()

    @property
    def connections(self) -> int:
        return sum(len(qs) for qs in self._queues.values())

    async def start(self, redis: Redis) -> None:
        self._redis = redis
        self._ready = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="realtime-hub")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._ready.wait(), timeout=5)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self._task = None

    async def _run(self) -> None:
        backoff = 0.5
        while True:
            assert self._redis is not None
            pubsub = self._redis.pubsub()
            try:
                await pubsub.psubscribe(keys.REALTIME_PATTERN)
                self._ready.set()
                backoff = 0.5
                async for message in pubsub.listen():
                    if message.get("type") == "pmessage":
                        self._deliver(message["channel"], message["data"])
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("realtime subscription dropped, reconnecting", exc_info=True)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10)
            finally:
                with contextlib.suppress(Exception):
                    await pubsub.aclose()

    def _deliver(self, channel: str, data: str) -> None:
        for queue in list(self._queues.get(channel, ())):
            if queue.full():  # a slow client loses its oldest event, never blocks the others
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            queue.put_nowait(data)

    def subscribe(self, channel: str) -> asyncio.Queue[str]:
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=200)
        self._queues[channel].add(queue)
        return queue

    def unsubscribe(self, channel: str, queue: asyncio.Queue[str]) -> None:
        subscribers = self._queues.get(channel)
        if subscribers is None:
            return
        subscribers.discard(queue)
        if not subscribers:
            self._queues.pop(channel, None)


hub = RealtimeHub()


def sse_event(data: dict | str, event_id: str | None = None) -> str:
    """Format one Server-Sent Event. Events are unnamed (plain "message"), so EventSource.onmessage
    receives every one; the JSON body carries a "type" field instead."""
    import json

    text = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"), default=str)
    lines = [f"id: {event_id}"] if event_id else []
    lines.extend(f"data: {line}" for line in (text.splitlines() or [""]))
    return "\n".join(lines) + "\n\n"
