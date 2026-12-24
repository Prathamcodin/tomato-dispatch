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
| `reconcile` | After Redis was away, customers see an old status; orders that nobody pays for or can deliver stay open for ever |
| `reclaim` | Jobs of dead workers, and the names of those workers, stay on Redis' lists for ever. The orders themselves are found by `recover` |

The first three are the feature. `riders` and `retry` make it quick when riders are short. The last three repair. The lanes
exist because all of this once stood in one queue, and new orders waited behind it:
[before and after](MEASUREMENTS.md#before-and-after-what-held-up-new-orders).

## What happens when a job gets lost

The queue is only the quick way to a worker. What says that an order needs a rider is its row in Postgres: READY, no
rider, no open offer. That is saved in the same transaction as the status change, so it can never be missing. (An outbox
table would say the same thing a second time.)

An order that needs somebody to look at it is always on one of three lists in Redis: *queued*, *being looked at*, or
*look again at this time*. Every second, one worker asks Postgres for the orders that nobody has looked at for too long,
and takes those that are on none of the lists. If that is still so half a second later, they were lost, and go back on the
queue. (An order whose offer was just closed is on no list for a few milliseconds.) An order that only waits its turn
is on the first list, so a long queue never makes itself longer.

| What was lost | The order is found |
|---|---|
| Its job never reached the queue: Redis was away, or the API died right after saving READY | within 3 to 4 s |
| Redis handed the job to a worker that could not listen: a paused container, a machine that slept | as soon as the worker goes on. After a read that broke off, it first asks Redis which jobs it was given already |
| A worker died with the job | after about 10 s: looking at an order takes milliseconds, so by then nobody is still at it. After about 15 s if it had been searched for a moment before |
| Redis lost all its data | within 3 to 4 s. One that had gone without a rider before: when riders come back online with their next ping, or after about 15 s |
| A worker died with free riders it was about to help | the orders they could have had are served by their own next look |

## Which order gets the rider

A rider is worth more to one order than to another. `scoring.rank` puts a number on it: how many kilometres later the food
arrives, minus one kilometre for every five minutes the order has waited. The lowest number wins. It is asked in two places, and they
have to agree: when a new order has found its rider (`engine._needier_order`: does somebody who waits need this one more?), and when a
rider gets a free place (`engine.work_for`). When more than a hundred orders wait around a rider, Postgres sorts by the same formula
(`_neediest_first`), so that the hundred we look at are the right ones.

**Do not raise the weight of waiting because an old order looks unfair.** That is what we had. It sounds kind, and it makes
riders cross the city with empty bags until everybody waits longer, the old order included. `python scripts/lab.py` shows it in
half a minute: change `WAITING_SECONDS_PER_KM` and look at the slowest 5%.

## Test runs are worlds of their own

`fleets.py` has one question, `fits`: may these riders work with those orders? For everybody who signs up the answer is always yes,
because they have no fleet. Riders and restaurants that the test hook makes in one call get the name of a new world and only find each
other. Without that, a test left a READY order behind, and the riders of the next test in the same place were busy with it before their
own orders came.

## If you change something

- **How riders are ranked:** only `scoring.py` and `route.py`. Both are plain functions without a database, and the test city
  (`scripts/lab.py`) uses them as they are. Try a new idea there first: it takes seconds, and a load test cannot show you what an
  evening does.
- **What was decided and why:** `engine._why` notes it with the offer, `explain.py` puts it into words. A new reason needs both.
- **When to look again:** `engine.retry_delay`. Longer than ten seconds, and `OVERDUE` in `worker.py` has to change with it.
- **A new reason to look at an order:** `queue.enqueue(redis, order_id, "your_reason")`, and a line in `timing.QUEUE_REASONS`.
- Then run `pytest tests/test_dispatch.py tests/test_queue.py tests/test_every_order.py tests/test_chaos.py`, and
  `python scripts/simulate.py --strict`. The first tells you if it is still correct, the second if it is still quick.
  `EVERY_ORDER=all pytest tests/test_every_order.py` tries every order of events and not only a part of them.
- And are your new tests any good? `python scripts/bugs.py app/dispatch/engine.py tests/test_dispatch.py` puts small bugs into the
  file, one at a time, and prints those that no test noticed.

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
