# How dispatch works, for somebody who has to change it

`app/dispatch` is the hardest part of this code. Half an hour with this page should be enough to find your way. The README
has the measurements; this is about *why the parts are there*.

## The one idea

**Postgres knows what is true. Redis only makes it quick.**

An order needs a rider when its row says so: `READY`, no `rider_id`, no open offer. Everything in Redis (queue, lanes,
positions) is a hint about where to look, and can be lost, doubled or out of date without doing harm. If you keep that
true, you cannot break the safety rules. If you ever read a decision from Redis without checking it in Postgres, you have.

## One order, step by step

| | What happens | Where |
|---|---|---|
| 1 | The restaurant says READY. The row is saved first, then a job is queued | `orders/service.py`, `queue.enqueue` |
| 2 | A worker reads the job | `worker.consume_loop`, `run_job` |
| 3 | Redis is asked who is near, before any lock is taken | `riders/locations.py` |
| 4 | One transaction: lock the order, rank the riders, lock the best one, check for a free slot, save the offer | `engine.dispatch_order`, `scoring.py`, `route.py` |
| 5 | The rider accepts: one `UPDATE` that only works while the offer is open and in time | `riders/offers.py` |
| 6 | Or 30 s pass: the offer is closed, and it starts again at 1 without the first step | `worker.expiry_loop` |

## What keeps it safe

Three constraints in the database, so not even wrong code gets past them (`app/models.py`): one open offer per order, one
accepted offer per order, and no rider over capacity. **The locks in `engine.py` are not what makes it correct.** They make
workers step aside for each other instead of running into those constraints.

One rule for locks: **first the order, then the rider, never the other way round**. A second order is only locked with
`SKIP LOCKED`. That is why there are no deadlocks.

## Why there are eight loops, and what happens without each

| Loop | Without it |
|---|---|
| `consume` | No order gets a rider |
| `expiry` | A rider who ignores an offer blocks that order for good |
| `presence` | Offers go to phones that are switched off |
| `riders` | An order that found nobody waits for its next retry (up to 10 s) although somebody just became free |
| `retry` | A rider who *drives* into range is never noticed: nothing announces that |
| `recover` | An order whose job got lost (Redis away, worker dead) never gets a rider |
| `reconcile` | After Redis was away, customers see an old status; unpaid orders stay open |
| `reclaim` | Jobs of dead workers, and the names of those workers, stay on Redis' lists for ever. The orders themselves are found by `recover` |

The first three are the feature. `riders` and `retry` make it quick when riders are short. The last three repair. The lanes
exist because all of this once stood in one queue, and new orders waited behind it: see the before/after table in the README.

## If you change something

- **How riders are ranked:** only `scoring.py` and `route.py`. Both are plain functions without a database.
- **When to look again:** `engine.retry_delay`. Longer than ten seconds, and `OVERDUE` in `worker.py` has to change with it.
- **A new reason to look at an order:** `queue.enqueue(redis, order_id, "your_reason")`, and a line in `timing.QUEUE_REASONS`.
- Then run `pytest tests/test_dispatch.py tests/test_queue.py tests/test_chaos.py`, and
  `python scripts/simulate.py --strict`. The first tells you if it is still correct, the second if it is still quick.

## Questions people ask

**Why not Celery?** Its jobs are "run this function". Ours is "make sure this order has a rider", which must survive the
loss of the job itself. We would still need Postgres as the record and the repair loops, plus Celery.

**Why not lock in Redis?** A Redis lock ends when its time is up, also when its owner is only slow. Then two workers hold it.
A row lock ends with its transaction, and the constraint is checked in the same transaction as the change.

**Why no outbox table?** The READY row is one. It is saved in the same transaction as the change, and `recover` reads it.

**Why does Redis answer with one piece of JSON?** (`_NEARBY` in `riders/locations.py`) The Redis client is written in Python
and takes an answer apart value by value. With 3,000 riders around one restaurant that took 128 ms, and the worker could do
nothing else meanwhile. As one text it is 35 ms. The other side of it: Redis packs that text, is busy for 19 ms instead of 11,
and does nothing else meanwhile either. So the scripts ask no question per rider, and the admin's map comes in pages of 500.

**Why do ids go to Postgres as texts, inside a SELECT of their own?** (`any_of` in `core/db.py`) Two surprises, both measured:

- The first time a connection sends a `uuid[]`, the driver stops to ask Postgres what that is. That is 25 ms, and 115 when
  twelve connections open at once, as after a restart in a rush. A `text[]` needs no question.
- Postgres keeps the plan of a statement. One made while the table was nearly empty compared every id with every row: twelve
  seconds for 10,000 riders. Now there is only one table to plan for, so the worst an old plan can do is read it once: 0.2 s.
