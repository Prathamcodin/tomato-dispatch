"""Where does the time go between "the food is ready" and the first offer?

Every dispatch carries a stopwatch. The results of the last thousand are kept in Redis, so the numbers are the same
whichever process is asked for them (GET /api/ops/dispatch, and the simulator's report), and a first offer that took
longer than a second is logged with its stages.

  enqueue         the order was marked READY -> its job is on the queue
  in_queue        ... -> a worker starts on it
  order_lookup    ... -> the worker knows where the restaurant is
  riders_nearby   ... -> Redis has told us who is around
  db_connection   ... -> we have a database connection
  scoring         ... -> loads and offers are read, and the riders are ranked
  reservation     ... -> the best one is locked, with a free slot
  commit          ... -> the offer is saved
"""

import json
import time

from redis.asyncio import Redis

from app.core import keys

STAGES = ("enqueue", "in_queue", "order_lookup", "riders_nearby", "db_connection", "scoring", "reservation", "commit")
KEPT = 1000


class Stopwatch:
    def __init__(self, queued_at: float | None = None) -> None:
        self.ms: dict[str, float] = {}
        self.queued_at = queued_at
        if queued_at is not None:
            self.ms["in_queue"] = max(0.0, time.time() - queued_at) * 1000
        self._last = time.perf_counter()

    def lap(self, stage: str) -> None:
        """Everything since the last lap was this stage. (Looking further out for riders adds to the same stages.)"""
        now = time.perf_counter()
        self.ms[stage] = self.ms.get(stage, 0.0) + (now - self._last) * 1000
        self._last = now

    def since_ready(self, ready_at: float) -> float:
        """Milliseconds from READY until now."""
        if self.queued_at is not None:
            self.ms["enqueue"] = max(0.0, self.queued_at - ready_at) * 1000
        return max(0.0, time.time() - ready_at) * 1000

    def rounded(self) -> dict[str, float]:
        return {stage: round(self.ms[stage], 1) for stage in STAGES if stage in self.ms}


async def keep(redis: Redis, watch: Stopwatch, total_ms: float) -> None:
    async with redis.pipeline(transaction=False) as pipe:
        pipe.lpush(keys.DISPATCH_TIMINGS, json.dumps({"total": round(total_ms, 1), **watch.rounded()}))
        pipe.ltrim(keys.DISPATCH_TIMINGS, 0, KEPT - 1)
        pipe.expire(keys.DISPATCH_TIMINGS, 24 * 3600)
        await pipe.execute()


def spread(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    values = sorted(values)
    return {"p50": values[len(values) // 2], "p95": values[min(len(values) - 1, int(len(values) * 0.95))], "max": values[-1]}


async def summary(redis: Redis) -> dict:
    """Only orders for which somebody was free: the others waited for a rider, not for us."""
    rows = [json.loads(row) for row in await redis.lrange(keys.DISPATCH_TIMINGS, 0, KEPT - 1)]
    return {
        "first_offers": len(rows),
        "ready_to_first_offer_ms": spread([row["total"] for row in rows]),
        "stages_ms": {stage: spread([row[stage] for row in rows if stage in row]) for stage in STAGES},
    }
