"""Where does the time go between "the food is ready" and the first offer?

Every dispatch carries a stopwatch. The results of the last thousand are kept in Redis, so the numbers are the same
whichever process is asked for them (GET /api/ops/dispatch, and the simulator's report), and a first offer that took
longer than a second is logged with its stages.

  enqueue         the order was marked READY -> its job is on the queue     (only when that job found somebody)
  waited          the order was marked READY -> the job that found somebody was queued   (all other first offers)
  rider_job_age   a rider's "I am free" job, from queued to a worker starting on it     (searches a free rider started)
  order_selection ... -> the orders waiting for that rider are chosen                    (the same)
  in_queue        the order's own job, from queued to a worker starting on it           (searches the order started)
  order_lookup    ... -> the worker knows where the restaurant is
  riders_nearby   ... -> Redis has told us who is around
  db_connection   ... -> we have a database connection
  scoring         ... -> loads and offers are read, and the riders are ranked
  reservation     ... -> the best one is locked, with a free slot
  commit          ... -> the offer is saved

Beside the times, the work is counted, day by day: how many searches there were and what came of them. One search per
new order is what it should be; many more mean that workers get in each other's way.
"""

import json
import time

from redis.asyncio import Redis

from app.core import keys
from app.core.time import utcnow

STAGES = ("enqueue", "waited", "rider_job_age", "order_selection", "in_queue", "order_lookup", "riders_nearby", "db_connection",
          "scoring", "reservation", "commit")  # fmt: skip
SERVER_STAGES = [stage for stage in STAGES if stage != "waited"]  # the server's own work
KEPT = 1000
COUNTED = (
    "searches",  # riders were really looked for; the jobs that ended before that are not among them
    "offered", "gave_way", "no_rider", "locked", "already_offered", "not_needed", "missing",  # DispatchResult.outcome
    "riders_woken", "glances", "lost_orders_found",
)  # fmt: skip


# Why the search that made an offer ran. Only "ready" is the server's own speed: the order had just become READY. The
# others say what the order had been waiting for: a rider to free up, an offer to run out or be declined, a retry.
TRIGGERS = ("ready", "handoff", "rider_free", "offer_expired", "offer_declined", "retry", "recovery", "other")
QUEUE_REASONS = {
    "ready": "ready", "retry": "retry", "offer_expired": "offer_expired", "offer_declined": "offer_declined",
    "offer_closed": "offer_expired", "reclaimed": "recovery", "reconcile": "recovery", "taken_back": "recovery",
    "gave_way": "retry", "locked": "retry", "failed": "retry",
}  # fmt: skip


def trigger_of(reason: str | None, *, rider_job: bool = False) -> str:
    return "rider_free" if rider_job else QUEUE_REASONS.get(reason or "", "other")


class Stopwatch:
    def __init__(self, queued_at: float | None = None, trigger: str = "other", *, rider_job: dict[str, float] | None = None) -> None:
        """queued_at: when the job that started this search was queued. rider_job: for a search a free rider started,
        how old their job was and how long choosing the order took (the order itself was not queued: in_queue is left out)."""
        self.ms: dict[str, float] = dict(rider_job or {})
        self.queued_at = queued_at
        self.trigger = trigger
        if queued_at is not None and rider_job is None:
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
            self.ms["enqueue" if self.trigger == "ready" else "waited"] = max(0.0, self.queued_at - ready_at) * 1000
        return max(0.0, time.time() - ready_at) * 1000

    def rounded(self) -> dict[str, float]:
        return {stage: round(self.ms[stage], 1) for stage in STAGES if stage in self.ms}


async def keep(redis: Redis, watch: Stopwatch, total_ms: float) -> None:
    async with redis.pipeline(transaction=False) as pipe:
        pipe.lpush(keys.DISPATCH_TIMINGS, json.dumps({"total": round(total_ms, 1), "trigger": watch.trigger, **watch.rounded()}))
        pipe.ltrim(keys.DISPATCH_TIMINGS, 0, KEPT - 1)
        pipe.expire(keys.DISPATCH_TIMINGS, 24 * 3600)
        await pipe.execute()


async def count(redis: Redis, **numbers: int) -> None:
    """Add to today's numbers (COUNTED)."""
    today = keys.dispatch_counts(utcnow().date())
    async with redis.pipeline(transaction=False) as pipe:
        for name, number in numbers.items():
            pipe.hincrby(today, name, number)
        pipe.expire(today, 48 * 3600)
        await pipe.execute()


def spread(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    values = sorted(values)
    p95, p99 = (values[min(len(values) - 1, int(len(values) * share))] for share in (0.95, 0.99))
    return {"p50": values[len(values) // 2], "p95": p95, "p99": p99, "max": values[-1]}


def _stages(rows: list[dict]) -> dict[str, dict[str, float] | None]:
    return {stage: spread([row[stage] for row in rows if stage in row]) for stage in SERVER_STAGES if any(stage in row for row in rows)}


async def summary(redis: Redis) -> dict:
    """The first offers of the last thousand orders, in milliseconds.

    found_at_once: found by the search that started when the order became READY. That is our own speed.
    found_after_waiting: found later, by what ended the wait (a rider freeing up, an offer running out, a retry, a handoff
    from another order's search). waited_ms is the time before that search began; search_ms is ours again.
    all_first_offers_ms: every first offer, whatever it waited for. The simulator reports the same names.
    today: the work of this day (UTC), counted (COUNTED)."""
    rows = [json.loads(row) for row in await redis.lrange(keys.DISPATCH_TIMINGS, 0, KEPT - 1)]
    counts = await redis.hgetall(keys.dispatch_counts(utcnow().date()))
    at_once = [row for row in rows if row.get("trigger", "ready") == "ready"]
    later = [row for row in rows if row.get("trigger", "ready") != "ready"]
    return {
        "first_offers": len(rows),
        "found_at_once": len(at_once),
        "ready_to_first_offer_ms": spread([row["total"] for row in at_once]),
        "all_first_offers_ms": spread([row["total"] for row in rows]),
        "stages_ms": {stage: spread([row[stage] for row in at_once if stage in row]) for stage in SERVER_STAGES
                      if stage not in ("rider_job_age", "order_selection")},
        "found_after_waiting": {
            trigger: {"orders": len(found), "waited_ms": spread([row.get("waited", 0.0) for row in found]),
                      "search_ms": spread([row["total"] - row.get("waited", 0.0) for row in found]), "stages_ms": _stages(found)}
            for trigger in TRIGGERS if (found := [row for row in later if row.get("trigger") == trigger])
        },
        "today": {name: int(counts.get(name, 0)) for name in COUNTED},
    }  # fmt: skip
