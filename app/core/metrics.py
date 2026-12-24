"""How many requests, how fast, how many failed: counted in memory, and added up in Redis every few seconds.

In memory, so that counting costs a request nothing. In Redis, so that GET /metrics gives the same answer whichever
API process is asked. While Redis is away the numbers wait here and are added later."""

import asyncio
import contextlib
import logging
from collections import Counter

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core import keys

log = logging.getLogger("tomato.metrics")

FLUSH_SECONDS = 5
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
BUCKETS_MS = (25, 50, 100, 250, 500, 1000, 2500, 5000)

_counts: Counter[str] = Counter()


def observe(method: str, route: str, status: int, ms: float, *, stream: bool) -> None:
    """route is the pattern (/api/orders/{order_id}), never the address: ids would make endless series."""
    method = method if method in METHODS else "other"  # strangers can send any word
    _counts[f"requests|{method}|{route}|{status}"] += 1
    if stream:  # open for minutes by design: a duration would say nothing
        return
    bucket = next((str(limit) for limit in BUCKETS_MS if ms <= limit), "+Inf")
    _counts[f"bucket|{method}|{route}|{bucket}"] += 1
    _counts[f"ms|{method}|{route}"] += round(ms)


async def flush(redis: Redis) -> None:
    if not _counts:
        return
    batch = _counts.copy()
    async with redis.pipeline(transaction=True) as pipe:
        for name, number in batch.items():
            pipe.hincrby(keys.HTTP_COUNTS, name, number)
        await pipe.execute()
    _counts.subtract(batch)  # only now: a flush that failed is tried again with everything in it
    for name in batch:
        if not _counts[name]:
            del _counts[name]


async def flush_loop(redis: Redis, stop: asyncio.Event) -> None:
    """Until stop is set, and then once more. It is told, and not cancelled: on Python 3.11 a cancel that arrives in the middle
    of a Redis command can get lost (asyncio.wait_for), and an app that waits for the end of this would never stop."""
    last = False
    while not last:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), FLUSH_SECONDS)
        last = stop.is_set()
        with contextlib.suppress(RedisError, OSError):  # Redis is away: others say so already
            await flush(redis)


async def server_errors(redis: Redis) -> tuple[int, int]:
    """(answers that were our fault, all answers) since counting began. A 503 while a store is away is one of them."""
    counts = await redis.hgetall(keys.HTTP_COUNTS)
    totals = [(name.rsplit("|", 1)[1], int(number)) for name, number in counts.items() if name.startswith("requests|")]
    return sum(n for status, n in totals if status.startswith("5")), sum(n for _, n in totals)


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def http_lines(counts: dict[str, str]) -> list[str]:
    """The request numbers in Prometheus' text format."""
    requests, durations = [], {}
    for name, number in sorted(counts.items()):
        kind, method, route, *rest = name.split("|")
        labels = f'method="{_label(method)}",route="{_label(route)}"'
        if kind == "requests":
            requests.append(f'tomato_http_requests_total{{{labels},status="{rest[0]}"}} {number}')
        elif kind == "bucket":
            durations.setdefault(labels, {})[rest[0]] = int(number)
        else:
            durations.setdefault(labels, {})["sum"] = int(number)
    lines = ["# HELP tomato_http_requests_total Answers by route and status", "# TYPE tomato_http_requests_total counter", *requests]
    lines += ["# HELP tomato_http_request_duration_seconds Time to answer, live streams left out",
              "# TYPE tomato_http_request_duration_seconds histogram"]  # fmt: skip
    for labels, found in durations.items():
        so_far = 0
        for limit in (*(str(b) for b in BUCKETS_MS), "+Inf"):
            so_far += found.get(limit, 0)
            le = limit if limit == "+Inf" else f"{int(limit) / 1000:g}"
            lines.append(f'tomato_http_request_duration_seconds_bucket{{{labels},le="{le}"}} {so_far}')
        lines.append(f"tomato_http_request_duration_seconds_sum{{{labels}}} {found.get('sum', 0) / 1000:g}")
        lines.append(f"tomato_http_request_duration_seconds_count{{{labels}}} {so_far}")
    return lines
