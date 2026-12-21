"""Realtime gateway fan-out.

Each API process holds exactly one Redis pattern subscription (rt:*) and hands messages to
in-memory queues of the SSE connections it serves. So 10,000 open tracking streams cost one
Redis connection per process, not 10,000.

One person cannot take up all the room: per process, the newest 5 streams of one person on the same
order (or rider feed) stay open, and the newest 500 in all. One more closes their oldest, rather than
being refused: a phone that lost its network leaves dead streams behind that look alive for minutes,
and the stream it opens next has to work.
"""

import asyncio
import contextlib
import json
import logging

from redis.asyncio import Redis

from app.core import keys

log = logging.getLogger("tomato.realtime")

STREAMS_PER_CHANNEL = 5
STREAMS_PER_PERSON = 500

Stream = asyncio.Queue[str | None]  # None: this stream was closed to make room for a newer one


class RealtimeHub:
    def __init__(self) -> None:
        self._queues: dict[str, set[Stream]] = {}
        # Everybody's open streams, oldest first: by person and channel, and by person alone.
        self._open: dict[object, dict[Stream, str]] = {}
        self._task: asyncio.Task | None = None
        self._tried = asyncio.Event()

    @property
    def connections(self) -> int:
        return sum(len(qs) for qs in self._queues.values())

    async def start(self, redis: Redis) -> None:
        """Returns once we are listening, or once the first attempt has failed. The app starts without Redis as
        well: this keeps trying in the background."""
        self._tried = asyncio.Event()
        self._task = asyncio.create_task(self._run(redis), name="realtime-hub")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._tried.wait(), timeout=5)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self._task = None

    async def _run(self, redis: Redis) -> None:
        backoff = 0.5
        while True:
            pubsub = redis.pubsub()
            try:
                await pubsub.psubscribe(keys.REALTIME_PATTERN)
                self._tried.set()
                backoff = 0.5
                async for message in pubsub.listen():
                    if message.get("type") == "pmessage":
                        self._deliver(message["channel"], message["data"])
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._tried.set()
                log.warning("realtime subscription dropped, reconnecting: %s: %s", type(exc).__name__, exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 5)
            finally:
                with contextlib.suppress(Exception):
                    await pubsub.aclose()

    def _deliver(self, channel: str, data: str) -> None:
        for queue in list(self._queues.get(channel, ())):
            if queue.full():  # a slow client loses its oldest event, never blocks the others
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            queue.put_nowait(data)

    def subscribe(self, channel: str, person: object) -> Stream:
        queue: Stream = asyncio.Queue(maxsize=200)
        self._queues.setdefault(channel, set()).add(queue)
        for group, most in (((person, channel), STREAMS_PER_CHANNEL), (person, STREAMS_PER_PERSON)):
            theirs = self._open.setdefault(group, {})
            theirs[queue] = channel
            if len(theirs) > most:
                oldest, its_channel = next(iter(theirs.items()))
                self.unsubscribe(its_channel, oldest, person)
                while not oldest.empty():  # what it had not sent yet does not matter any more
                    oldest.get_nowait()
                oldest.put_nowait(None)
        return queue

    def unsubscribe(self, channel: str, queue: Stream, person: object) -> None:
        """Harmless when repeated: a stream that was closed to make room still tidies up after itself."""
        listening = self._queues.get(channel, set())
        listening.discard(queue)
        if not listening:
            self._queues.pop(channel, None)
        for group in ((person, channel), person):
            theirs = self._open.get(group, {})
            theirs.pop(queue, None)
            if not theirs:
                self._open.pop(group, None)


hub = RealtimeHub()


def sse_event(data: dict | str, event_id: str | None = None) -> str:
    """Format one Server-Sent Event. Events are unnamed (plain "message"), so EventSource.onmessage
    receives every one; the JSON body carries a "type" field instead."""
    text = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"), default=str)
    lines = [f"id: {event_id}"] if event_id else []
    lines.extend(f"data: {line}" for line in (text.splitlines() or [""]))
    return "\n".join(lines) + "\n\n"


CLOSED = sse_event({"type": "closed", "reason": "opened_elsewhere"})  # the last event of a stream that made room
