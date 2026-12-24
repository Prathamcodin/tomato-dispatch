"""Realtime gateway fan-out.

Each API process holds exactly one Redis pattern subscription (rt:*) and hands messages to
in-memory queues of the SSE connections it serves. So 10,000 open tracking streams cost one
Redis connection per process, not 10,000.

One person cannot take up all the room: the newest 5 streams of one person on the same order (or rider
feed) stay open, and the newest 500 in all, counted over every API process through Redis. One more
closes their oldest, wherever it is, rather than being refused: a phone that lost its network leaves
dead streams behind that look alive for minutes, and the stream it opens next has to work. Streams
say every 15 s that they are still open, so those of a process that died stop counting within a
minute. Without Redis, each process keeps the same limits on its own.
"""

import asyncio
import contextlib
import json
import logging
import signal
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Annotated

from fastapi import Header
from redis.asyncio import Redis

from app.core import keys
from app.core.redis import LuaScript

log = logging.getLogger("tomato.realtime")

STREAMS_PER_CHANNEL = 5
STREAMS_PER_PERSON = 500
ALIVE_EVERY_SECONDS = 15
GONE_AFTER_SECONDS = 60  # a stream that has not said it is open for this long belongs to a process that died

# Note a new stream, forget the ones that stopped saying they are alive, and return the oldest ones over each limit.
_CLAIM = LuaScript("""
local now, gone_before, id = tonumber(ARGV[1]), tonumber(ARGV[2]), ARGV[3]
redis.call('ZADD', KEYS[3], now, id)
redis.call('ZADD', KEYS[1], now, id)
redis.call('ZADD', KEYS[2], now, id)
local close = {}
local function trim(key, most)
  local live = {}
  for _, s in ipairs(redis.call('ZRANGE', key, 0, -1)) do
    local seen = tonumber(redis.call('ZSCORE', KEYS[3], s))
    if seen == nil or seen < gone_before then
      redis.call('ZREM', key, s)
    else
      live[#live + 1] = s
    end
  end
  for i = 1, #live - most do
    close[#close + 1] = live[i]
    redis.call('ZREM', key, live[i])
  end
end
trim(KEYS[1], tonumber(ARGV[4]))
trim(KEYS[2], tonumber(ARGV[5]))
redis.call('ZREMRANGEBYSCORE', KEYS[3], '-inf', gone_before)
for i = 1, 3 do redis.call('EXPIRE', KEYS[i], 3600) end
return close
""")

Stream = asyncio.Queue[str | None]  # None: this stream ends here, and hub.last_event says why


class RealtimeHub:
    def __init__(self) -> None:
        self._queues: dict[str, set[Stream]] = {}
        # Everybody's open streams, oldest first: by person and channel, and by person alone.
        self._open: dict[object, dict[Stream, str]] = {}
        self._task: asyncio.Task | None = None
        self._tried = asyncio.Event()
        # Streams by their id, for a close that comes from another process.
        self._by_id: dict[str, tuple[str, Stream, object]] = {}
        self._id_of: dict[Stream, str] = {}
        self._forgetting: set[asyncio.Task] = set()
        self._stopping = False

    @property
    def connections(self) -> int:
        return sum(len(qs) for qs in self._queues.values())

    @property
    def last_event(self) -> str:
        return RESTARTING if self._stopping else CLOSED

    async def start(self, redis: Redis) -> None:
        """Returns once we are listening, or once the first attempt has failed. The app starts without Redis as
        well: this keeps trying in the background."""
        self._tried, self._stopping = asyncio.Event(), False
        self._task = asyncio.create_task(self._run(redis), name="realtime-hub")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._tried.wait(), timeout=5)

    async def stop(self) -> None:
        while self._task and not self._task.done():
            self._task.cancel()  # again if need be: on Python 3.11 one that arrives in the middle of a Redis command can get lost
            await asyncio.wait([self._task], timeout=1)
        self._task = None

    async def _run(self, redis: Redis) -> None:
        backoff = 0.5
        while True:
            pubsub = redis.pubsub()
            try:
                await pubsub.psubscribe(keys.REALTIME_PATTERN)
                async for message in pubsub.listen():
                    if message["type"] == "pmessage":
                        self._deliver(message["channel"], message["data"])
                    elif message["type"] == "psubscribe":  # Redis says yes. Until then it was only asked, and nothing would arrive
                        self._tried.set()
                        backoff = 0.5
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
        if channel.startswith("rt:close:"):
            if found := self._by_id.get(channel.removeprefix("rt:close:")):
                self._close(*found)
            return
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
                self._close(its_channel, oldest, person)
        if self._stopping:
            self._end(queue)
        return queue

    def _close(self, channel: str, queue: Stream, person: object) -> None:
        """Make room: the stream's last event is "closed"."""
        self.unsubscribe(channel, queue, person)
        self._end(queue)

    @staticmethod
    def _end(queue: Stream) -> None:
        while not queue.empty():  # what it had not sent yet does not matter any more
            queue.get_nowait()
        queue.put_nowait(None)

    def end_all(self) -> None:
        self._stopping = True
        for queue in [queue for queues in self._queues.values() for queue in queues]:
            self._end(queue)

    async def claim(self, redis: Redis, channel: str, person: object, queue: Stream) -> None:
        """Count this stream with the person's streams on every process; close the oldest ones over the limits."""
        stream_id = uuid.uuid4().hex
        self._by_id[stream_id], self._id_of[queue] = (channel, queue, person), stream_id
        now = time.time()
        try:
            over = await _CLAIM(
                redis,
                [keys.streams(person, channel), keys.streams(person), keys.streams_alive(person)],
                [repr(now), repr(now - GONE_AFTER_SECONDS), stream_id, STREAMS_PER_CHANNEL, STREAMS_PER_PERSON],
            )
            for old in over or []:
                if found := self._by_id.get(old):
                    self._close(*found)
                else:
                    await redis.publish(keys.close_channel(old), "x")
        except Exception as exc:  # Redis is away: the limits of this process still hold
            log.warning("could not count the stream with the others: %s: %s", type(exc).__name__, exc)

    async def still_open(self, redis: Redis, person: object, queue: Stream) -> None:
        if stream_id := self._id_of.get(queue):
            with contextlib.suppress(Exception):
                await redis.zadd(keys.streams_alive(person), {stream_id: time.time()}, xx=True)

    def release(self, redis: Redis, channel: str, person: object, queue: Stream) -> None:
        """The stream ended: stop counting it, here and in Redis (in the background, it may be ending on a cancel)."""
        self.unsubscribe(channel, queue, person)
        stream_id = self._id_of.pop(queue, None)
        if stream_id is None:
            return
        self._by_id.pop(stream_id, None)

        async def forget() -> None:
            with contextlib.suppress(Exception):
                async with redis.pipeline(transaction=False) as pipe:
                    for key in (keys.streams(person, channel), keys.streams(person), keys.streams_alive(person)):
                        pipe.zrem(key, stream_id)
                    await pipe.execute()

        task = asyncio.get_running_loop().create_task(forget())
        self._forgetting.add(task)
        task.add_done_callback(self._forgetting.discard)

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


@contextlib.contextmanager
def streams_end_when_told_to_stop() -> Iterator[None]:
    """uvicorn waits for open requests before it stops, and a live stream never ends by itself. An update would have to wait
    until Docker loses its patience, and cut everybody off in the middle. So they say goodbye first, and come back to the
    new version."""
    if threading.current_thread() is not threading.main_thread():  # only the main thread hears signals
        yield
        return
    loop, handlers = asyncio.get_running_loop(), {}

    def on_stop(number: int, frame: object) -> None:
        loop.call_soon_threadsafe(hub.end_all)
        if callable(handlers[number]):  # uvicorn's own
            handlers[number](number, frame)

    for number in (signal.SIGTERM, signal.SIGINT):
        handlers[number] = signal.signal(number, on_stop)
    try:
        yield
    finally:
        for number, handler in handlers.items():
            signal.signal(number, handler or signal.SIG_DFL)


# The id of the last event of a stream that is over. A browser's EventSource opens a stream again after any end, for ever,
# and says which event it saw last. If that was this one, the answer is 204: the only one that makes it stay away.
THE_END = "end"
LastEventId = Annotated[
    str | None, Header(alias="Last-Event-ID", description="Browsers send it by themselves when they open a stream again")
]


def event_id(*, last: bool = False) -> str:
    return THE_END if last else f"{int(time.time() * 1000)}"


def sse_event(data: dict | str, event_id: str | None = None) -> str:
    """Format one Server-Sent Event. Events are unnamed (plain "message"), so EventSource.onmessage
    receives every one; the JSON body carries a "type" field instead."""
    text = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"), default=_plain)
    lines = [f"id: {event_id}"] if event_id else []
    lines.extend(f"data: {line}" for line in (text.splitlines() or [""]))
    return "\n".join(lines) + "\n\n"


def _plain(value: object) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


# The last event of a stream that we end, and what to do then: stay away; open it again in a moment; log in again first.
CLOSED = sse_event({"type": "closed", "reason": "opened_elsewhere"}, THE_END)
RESTARTING = sse_event({"type": "closed", "reason": "restarting"})
TOKEN_EXPIRED = sse_event({"type": "closed", "reason": "token_expired"})
