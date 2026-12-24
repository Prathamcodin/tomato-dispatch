# Tomato: food-delivery dispatch backend

Orders, payments, rider locations, dispatch, live tracking and AI support for a city doing 50,000 orders a day.
When food is ready, the nearest free rider gets a 30-second offer; if they don't take it, the next rider does.
No order ever goes to two riders, no rider ever carries more than they can, and the customer watches the
rider move with an ETA that updates on every ping.

![The start page: one order from payment to delivery, with a forged payment, 20 accepts at once and a question to support](docs/images/start-page.png)

- **Start page:** `/` In test mode it plays one real order in your browser, as in the picture, and makes test logins
- **API docs:** `/docs` (Swagger) and `/redoc`
- **Live map:** `/live` (test mode, no login) shows test riders moving, their loads and open orders, without names or ids;
  run the simulator to watch it
- **Ops map:** `/ops` shows riders moving, their loads, open orders and the two safety counters
  (orders accepted twice, riders over capacity) for everybody, updating every 2 s. Log in as admin.
- **Stack:** Python 3.12, FastAPI, PostgreSQL 16 (SQLAlchemy 2 async, Alembic), Redis 7 (GEO, Streams, pub/sub), Claude for AI support
- **Guides:** [architecture](ARCHITECTURE.md) with the data model and the trade-offs, [how dispatch works](docs/DISPATCH.md) for
  whoever changes it, [runbook](docs/RUNBOOK.md) for whoever runs it
- **One deployable** with clear modules; the dispatch worker can run inside the API process or as separate processes

## Contents

- [Quick start](#quick-start)
- [Test logins](#test-logins)
- [Feature status](#feature-status)
- [Architecture](#architecture)
- [API](#api)
- [Order state machine](#order-state-machine)
- [Dispatch: no double assignment, late accepts, scaling location writes](#dispatch)
- [Live tracking and ETA](#live-tracking-and-eta)
- [Payments](#payments)
- [AI support and delay reasons](#ai-support-and-delay-reasons)
- [Security, and what happens when something breaks](#security-and-what-happens-when-something-breaks)
- [Bonus features](#bonus-features)
- [Tests and the load simulator](#tests-and-the-load-simulator)
- [Deployment](#deployment)
- [Running it: backups, alerts, updates](#running-it-backups-alerts-updates)
- [How AI was used](#how-ai-was-used)
- [Configuration](#configuration)

## Quick start

```bash
docker compose up --build
# start page on http://localhost:8000, API docs at http://localhost:8000/docs
```

That starts Postgres, Redis, a one-off migration, the API, and a separate dispatch worker. To watch parallel
dispatch stay safe, run three workers: `docker compose up --build --scale worker=3`. The admin login for `/ops`
is `admin@tomato.local` / `admin-password-change-me` (local only: a deployment refuses to start with it).

Run the end-to-end checks and the load test against it:

```bash
pip install -r requirements-dev.txt
python scripts/smoke.py                                   # happy path, step by step, with checks
python scripts/simulate.py --orders 300 --duration 120    # 100 moving riders, 300 orders in 2 minutes
```

Local development without containers for the app itself:

```bash
docker compose up -d postgres redis      # host ports 5433 and 6380
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env
alembic upgrade head
uvicorn app.main:app --reload            # dispatch worker runs embedded (WORKER_MODE=embedded)
pytest -q                                # uses its own database (tomato_test) and Redis DB 15
```

## Test logins

In test mode (`EVAL_MODE=true`) nobody has to share a password. Everybody gets people of their own, who cannot get in each
other's way:

| How | What you get |
|---|---|
| "Make test logins" on the start page | A customer, a restaurant and a rider, each with a token. In `/docs`, press *Authorize* and paste one |
| `POST /api/eval/actors`, the brief's test hook | As many as you like, with tokens, and no login needed (example below) |
| `POST /api/auth/register` | A customer, restaurant or rider of your own, with an email and a password. No mail is sent, so any address will do |
| Admin | On your own computer `admin@tomato.local` / `admin-password-change-me`. The live server's admin is not public, because an admin can cancel anybody's order. `/live` shows the same map to everybody |

```bash
curl -X POST http://localhost:8000/api/eval/actors -H "Content-Type: application/json" \
  -d '{"riders": 3, "restaurants": 1, "customers": 1, "near": {"lat": 12.9716, "lng": 77.5946}, "rider_capacity": 2}'
```

Test riders are online where the hook put them for 60 s, and longer with every location they send.

## Feature status

| The brief asks for | Status | Checked by (in `tests/`, unless it says otherwise) |
|---|---|---|
| **M1** Four roles with JWT, validation, one error format | done | `test_security`, `test_sessions`, `test_contract`, `test_hostile` |
| **M2** Order states, cancellation rules, idempotent creation | done | `test_orders`, `test_chaos` |
| **M3** Rider positions in Redis GEO, offline after 60 s | done | `test_dispatch`, `test_hardening`, and [2,000 pings a second](#how-location-writes-scale) |
| **M4** Nearest free rider first, 30 s to accept, safe in parallel | done | `test_dispatch`, `test_queue`, and the [load runs](#tests-and-the-load-simulator) |
| **M5** Live tracking with an ETA that updates | done, with SSE | `test_tracking`, and the load runs, which follow 20 orders live |
| **M6** Signed payment webhook, each event once, no cooking before the payment | done | `test_payments` |
| **M7** Support answers from real order data through tool calls, delay reasons for ops | done. Claude needs `ANTHROPIC_API_KEY`; without it, plain answers from the same data | `test_support`, `test_support_matrix`, `test_ops` |
| **G1** Tests for dispatch races | done | `test_dispatch`, `test_queue`, `test_chaos` |
| **G2** Simulator with 200 orders and 100 moving riders | done, usually with 300 orders | `scripts/simulate.py`; `test_simulator` checks that it notices what is wrong |
| **Bonus** Two orders on one route, surge, rate limits | done | `scripts/demo_bonus.py`, `test_route`, `test_dispatch`, `test_ratelimit` |
| **Not asked for** | [backups, alerts, updates without a break](#running-it-backups-alerts-updates), logins that renew themselves, menus, part payments and refunds we owe, a live map | `test_watch`, `test_sessions`, `deploy/drill.sh` |

**Not done:** nobody sends refunds (we record and list exactly what is owed), the ETA knows no traffic jams, and one server is
a single point of failure. The tests give Claude's part prepared answers through the real SDK; it has not run with a real key yet.

## Architecture

**Postgres knows what is true, Redis only makes it quick.** The API saves an order and leaves a job in Redis. A worker in a
process of its own finds the best rider, locks the order and the rider in Postgres, and saves the offer. Everything in Redis
(positions, jobs, live events, caches, limits) can be lost without an order going to two riders. It comes back from Postgres,
or with the riders' next pings.

**[ARCHITECTURE.md](ARCHITECTURE.md)** has the diagram, the path of one order step by step, the data model, and what we gave
up for what.

## API

Auth is `Authorization: Bearer <JWT>` with one of four roles: customer, restaurant, rider, admin. Every error, validation
included, has the same shape, and `/docs` says so for every endpoint (`tests/test_contract.py` sends real requests and
checks each answer against the documented status and schema):

```json
{"error": {"code": "INVALID_TRANSITION", "message": "Cannot move an order from PLACED to READY",
           "details": {"from": "PLACED", "to": "READY", "allowed": ["ACCEPTED", "CANCELLED"]},
           "request_id": "3b1f..."}}
```

| Method and path | Who | What |
|---|---|---|
| `POST /api/orders` | customer | Place an order. The `Idempotency-Key` header is required (`422` without it); a repeat within seven days returns the same order (`Idempotent-Replayed: true`) |
| `GET /api/orders/{id}` | parties of the order | Order with `id`, `status`, `total`, live ETA, and the rider's position while they work on it |
| `GET /api/orders` | anyone logged in | My orders, newest first (admins: everybody's). Filters: `status`, `refund_due=true` |
| `POST /api/orders/{id}/status` | per transition | Body `{"status": "READY"}`. Only legal moves, by the right role |
| `GET /api/orders/{id}/track` | parties of the order | **SSE** live stream (see below) |
| `GET /api/orders/{id}/events` | parties of the order | Full timeline: status changes, offers, payments. Only admins see which riders were asked, from how far, and what an offer was batched with |
| `POST /api/riders/{id}/location` | that rider | Ping `{"lat", "lng"}` (optional `speed_kmh`, `heading`) |
| `GET /api/riders/{id}/offers` | that rider | `{"offers": [{"offer_id", "order_id", "expires_at", ...}]}` |
| `POST /api/riders/{id}/offers/{offerId}/accept` | that rider | Accept within 30 s |
| `POST /api/riders/{id}/offers/{offerId}/decline` | that rider | Decline within 30 s; the order moves on at once. Later, the offer has expired: `409 OFFER_EXPIRED`, as for an accept |
| `GET /api/riders/{id}/stream` | that rider | SSE feed of new offers |
| `POST /api/payments/webhook` | payment provider | Signed `payment.succeeded` / `payment.failed` events |
| `POST /api/support/ask` | customer, restaurant, admin | `{"order_id", "question"}` |
| `GET /api/riders/{id}` | that rider | Load, position, and the planned stops in order (`route`) |
| `GET`, `PUT /api/restaurants/{id}/menu` | anyone logged in; that restaurant | Read or publish a menu |
| `GET /api/ops/overview`, `/delays`, `/riders`, `/orders`, `/surge`, `/dispatch` | admin | Live numbers, delay reasons, map data, surge; how long each stage of dispatch takes, how many searches it needed, what is waiting |
| `GET /api/live/map` | anyone (test mode only) | What `/live` shows: test riders and orders, no ids or names |
| `POST /api/ops/orders/{id}/take-back` | admin | Take an accepted order back from a rider who cannot collect it |
| `POST /api/auth/register`, `/login`, `GET /api/auth/me` | anyone | Accounts and tokens |
| `POST /api/auth/refresh`, `/logout` | whoever has the refresh token | Renew a login without the password; end it on this device |
| `GET /api/ops/health` | admin | What is wrong right now, if anything: the watchdog's checks |
| `GET /metrics` | admin, or `METRICS_TOKEN` | Prometheus format: requests by route and status, how long they take, dispatch, riders |
| `POST /api/eval/actors` | test hook | Create riders, restaurants and customers with tokens; each run is a fleet of its own |

**Who sees an order:** its customer, its restaurant, the rider who has it now, and admins. A rider who is only being
asked sees the job (stops, items, total) without the customer's id or notes, and only while the offer is open: declining,
letting it expire or losing the order ends their access, and closes a tracking stream they had open. **The rider's
position** is shown from the moment they accept until DELIVERED or CANCELLED, and never after it, in no answer,
list, stream or AI reply. It works the other way round as well: once the order is finished, the rider's history keeps
the job but no longer the customer's address, id or notes.

Values are strictly validated; names are forgiving (`lat`/`latitude`, `qty`/`quantity`, `restaurantId`/`restaurant_id`,
`dropLocation`/`delivery_address`/`destination`) because the brief does not define the order body, and unknown fields are
ignored. **A place to deliver to is never one of those:** it is used, or the order is refused. An address in words
only is kept as a note for the rider in test mode (the food goes to the customer's saved location) and refused with
`422 COORDINATES_REQUIRED` otherwise.

The door is read only from names that say it is one: `delivery` and its other words (`dropoff`, `destination`,
`location`, `delivery_address`, ...), as `{"lat", "lng"}`, `[lat, lng]`, `"lat, lng"` or GeoJSON, or as a pair like
`delivery_lat` + `delivery_lng`. Half a pair is refused with `422`. Numbers anywhere else are never taken for a place:
`{"delivery_window": [12, 14]}` is a time, and metadata is metadata.

**Prices.** The server works out the total. If the restaurant has published a menu, only the menu's prices count:
a price sent by the customer is ignored, and an item that is not on the menu is refused. A restaurant
without a menu cannot take orders (`422 MENU_REQUIRED`), except in test mode (`EVAL_MODE=true`): the restaurants of the
test hook have no menu, so there the item prices in the request are used. An order with nothing in it, or worth
nothing, is refused.

**Distance.** An address more than 15 km (straight line) from the restaurant is refused with `422 DELIVERY_TOO_FAR`.

## Order state machine

```
PLACED ──> ACCEPTED ──> READY ──> PICKED_UP ──> DELIVERED
   │           │          │           │
   └───────────┴──────────┴───────────┴──────> CANCELLED
```

| Move | Who may make it | Guard |
|---|---|---|
| PLACED → ACCEPTED | restaurant, admin | payment must have succeeded |
| ACCEPTED → READY | restaurant, admin | starts dispatch |
| READY → PICKED_UP | the assigned rider, restaurant, admin | a rider must be assigned |
| PICKED_UP → DELIVERED | the assigned rider, admin | frees the rider's slot |
| PLACED / ACCEPTED → CANCELLED | customer, restaurant, admin | before the food is ready |
| PLACED → CANCELLED | the system | not paid in full, and nothing heard about a payment for 30 minutes |
| READY → CANCELLED | restaurant, admin | the customer can no longer cancel once food is made |
| PICKED_UP → CANCELLED | admin | food is on the road |

DELIVERED and CANCELLED are final. Any other move returns `409 INVALID_TRANSITION`; a move by the wrong role
returns `403`. Repeating the current status is a harmless no-op (safe retries). Cancelling releases the rider's
slot, withdraws any open offer, and marks a paid order `REFUND_DUE`. Each transition locks the order row, so two
simultaneous changes cannot both apply.

Restaurants can switch on auto-accept, which confirms an order the moment its payment succeeds. Test
restaurants from `/api/eval/actors` have it on; a restaurant that then sends `ACCEPTED` anyway gets a 200.

## Dispatch

1. When an order becomes READY, a job goes onto a **Redis Stream**, and a consumer group hands it to one worker. An order
   has at most one job there, however much happens to it meanwhile. If the job never arrives, or its worker dies, the
   order is [found again within seconds](#what-happens-when-a-job-gets-lost).
2. The worker asks Redis for the online riders around the restaurant (**`GEOSEARCH`**): everyone within 3 km, then
   everyone within 8 km if somebody further out could still be the better choice. There is no "nearest N" cut-off:
   the nearest riders may all be full, and the free one stands just behind them.
3. In one Postgres transaction it **locks the order row** (`FOR NO KEY UPDATE SKIP LOCKED`), keeps the riders who have
   a free slot and were not just asked about this order, and ranks them (see below). It **locks the best rider's
   row**, re-checks `active_orders + open offers < capacity`, and creates an offer that expires in 30 s by the
   **database clock**.
4. The rider accepts in one transaction. If 30 s pass, the expiry sweeper (every 0.5 s) closes the offer and the order
   goes to the next rider at once.
5. **Only orders that need a rider now are on that queue.** Everything else has a lane of its own beside it, so it never
   stands in front of a new order:
   - **Riders who can take another order**, because they delivered, declined, let an offer go or came online. An order
     that went without is served within a tenth of a second, not at its next retry. A worker takes up to 25 of them at
     once, and one question answers for all, nearly always with no: is any order left waiting? They leave new orders
     alone, which have a job of their own. So a hundred riders coming online together hold up nobody.
   - **Orders that went without a rider** are looked at again after 0.5 s, then 2 s, backing off to 10 s, and after five
     minutes slowly to 2 min. That only has to catch what no event announces, such as a rider riding into range. A
     quick glance (is anybody of this fleet free near here?) comes before a full search. So however many orders wait,
     on a busy evening or after a test that was walked away from, a new one does not wait behind them.
6. Riders only get orders of their own fleet. Each call of the test hook that creates riders and restaurants together
   makes a new fleet, so test runs in the same place cannot take each other's riders or inherit each other's leftover
   orders. Everybody who signs up normally has no fleet, which fits every one.
7. Test riders can be asked before their first ping: they count as standing where the test hook put them, for 60 s, and
   only when nobody who has pinged can take the order.
8. A rider silent for 60 s goes offline and loses any offer not yet accepted; an accept that arrives before the sweep
   does is refused all the same (`409 RIDER_OFFLINE`: nobody knows where they are). A rider who pings again a moment
   later keeps any offer made to them since. An **accepted** order never moves by itself: ops see it as RIDER_OFFLINE
   and can take it back with one call.

**Who gets the order.** A rider's score is how many kilometres later the food arrives than if a free rider already
stood at the restaurant. For an idle rider that is simply the distance, so the nearest one wins. For a rider with one
order and a free slot it is the detour through the stops they already have.

**Which order gets the rider.** Before a new order takes a rider, any order that already went without one is
considered for the same rider, and every 10 seconds it has waited count as 1 km closer. A new order next door cannot
keep jumping the queue.

**The route planner** (`app/dispatch/route.py`) decides the order of a rider's stops: the order accepted
first leads, and another stop goes first only if it adds at most 1 km. Dispatch, ETAs, live tracking and the rider app
all use this one plan, so they cannot disagree.

### How double assignment is prevented

Two layers, each enough on its own, and locks that cannot get stuck:

- **One rider column.** `orders.rider_id` is a single column, and the accept sets it with
  `UPDATE orders SET rider_id = ? WHERE id = ? AND rider_id IS NULL AND status = 'READY'`. Only one
  transaction can ever change that row from "no rider"; any other changes 0 rows and rolls back.
- **One open offer per order.** A partial unique index (`UNIQUE (order_id) WHERE status = 'PENDING'`) means
  Postgres itself refuses a second open offer, even if two workers raced past the order lock. A second index
  refuses a second ACCEPTED offer.
- **Locks that cannot form a circle.** Dispatch and accept both lock the order first, then the rider; dispatch gives a
  full rider's lock back before trying the next one; and a second order is only ever locked with `SKIP LOCKED`, which
  never waits. `tests/test_dispatch.py` has 24 dispatchers fighting over 8 riders, and an accept colliding with the
  expiry sweeper.

Capacity works the same way: the accept runs
`UPDATE riders SET active_orders = active_orders + 1 WHERE id = ? AND active_orders < capacity`, and a CHECK
constraint (`active_orders <= capacity`) makes Postgres reject anything above capacity even if the code were
wrong. Offers themselves are only made when `active_orders + open offers < capacity`, under the rider's row lock.

Proved by `tests/test_dispatch.py` (20 parallel dispatches of one order make one offer; 10 parallel accepts of
one offer have one winner; three workers with every accept sent twice) and by the simulator below.

### What happens when a rider accepts after the timeout

The accept's `UPDATE offers SET status = 'ACCEPTED' WHERE ... AND status = 'PENDING' AND expires_at > clock_timestamp()`
changes 0 rows, so nothing is assigned and the rider gets `409 OFFER_EXPIRED`. The deadline is checked against
the database clock inside the transaction, so it holds even if the expiry sweeper has not run yet; in that
case the accept itself marks the offer expired and re-queues the order. If the sweeper got there first, the
order is already on its way to the next rider. Either way the order is never assigned to the late rider, and
an accept racing the sweeper is serialized by the offer's row lock.

### What happens when a job gets lost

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

### How location writes scale

A ping never touches Postgres. It is one Lua script in Redis (one round trip, atomic): `GEOADD` the position,
`ZADD` the last-seen time, `HSET` the smoothed speed and heading, read the rider's active orders, then one
`PUBLISH` per order they carry with a fresh ETA. Riders silent for 60 s are swept out of the GEO set by an atomic
Lua script, so nearest-rider queries only ever see online riders.

Measured on a laptop with k6, 2,000 riders and one API container:

| Load | API processes | Result |
|---|---|---|
| 1,000 pings/s | 2 | no failures, median 2 ms, p95 about 130 ms |
| 2,000 pings/s | 2 | too much for two processes: about 1,620/s served, the rest queued, **still no failures** |
| 2,000 pings/s | 4 | no failures, median 3 ms, p95 123 ms; Redis at 46% of one core |

10,000 riders pinging every 5 s are 2,000 pings/s, so the API processes are the limit, not Redis. They are stateless:
add processes (`WEB_CONCURRENCY`) or replicas. By the same measurement one Redis would be full at roughly 4,000 pings/s;
beyond that, shard the GEO set by city zone.

## Live tracking and ETA

`GET /api/orders/{id}/track` is a Server-Sent Events stream (`Authorization` header, or `?token=` for
browser `EventSource`). The first event is a full snapshot; after that, a `location` event arrives with every
rider ping and a `status` event with every change. The stream ends after DELIVERED or CANCELLED. Redis pub/sub can lose a
message, so every event carries the order's `version`: an event overtaken by a newer one is dropped, and a stream that has
been quiet for 15 s compares versions (with Postgres, if the cache has lost the order) and sends a new snapshot if it
missed something. Events are
unnamed (`onmessage` gets them all) and carry their kind in `type`:

```
data: {"type":"location","order_id":"9c1e...","status":"PICKED_UP","version":6,"rider_id":"4f2a...",
       "rider":{"id":"4f2a...","lat":12.9741,"lng":77.6012,"speed_kmh":19.4,"online":true,"updated_at":"..."},
       "location":{"lat":12.9741,"lng":77.6012},
       "eta":{"seconds":412,"minutes":7,"at":"2026-12-21T09:42:10+00:00","stage":"on_the_way"},
       "eta_seconds":412,"eta_minutes":7,"ts":"2026-12-21T09:35:18+00:00"}
```

Types: `snapshot`, `status`, `assigned`, `location`, `eta` (every 15 s while nothing else happens, so the time also counts
down while the food is cooking), `rider_offline` (no ping for a minute; the next `location` means they are back),
`dispatch` (finding a rider), `closed` (we end the stream; its `reason` is `opened_elsewhere`, `restarting` during an
update: open it again in a moment, as browsers do by themselves, or `token_expired`: log in again first).

**When a connection breaks,** a browser's `EventSource` opens it again after 3 s (the stream asks for that). Nothing is
replayed, because nothing has to be: the first event of every connection is the whole state of the order, so whatever
happened in between is in it. The last event of a finished order has the id `end`. A browser that comes back with it gets a
`204`, the only answer that makes it stay away. A rider's feed works the same way: it begins with the offers that are open
now. And when it has been quiet for 15 s, it looks for offers whose message was lost.

**Limits.** One person can have five streams of the same order open, and 500 in all, counted over every API process
through Redis (each process on its own while Redis is away). One more closes
their oldest, which ends with a `closed` event. The newest is never the one refused: a phone that lost its network
leaves dead streams behind that look alive for minutes, and the one it opens next has to work.

**ETA model.** Travel time is straight-line distance × 1.3 (road factor) ÷ speed, where speed is the rider's own
recent average from their pings (smoothed, clamped to 8–45 km/h) or 20 km/h when unknown. While cooking: kitchen time
left + finding a rider + the ride. Once a rider is assigned: their planned stops up to this customer's door, with
90 s for each stop on the way. So if the rider has another delivery first, this customer's ETA says so. Reading the
order and watching the stream use the same calculation.

**Fan-out.** Each API process keeps one Redis pattern subscription and passes messages to the in-memory queues
of its SSE connections, so thousands of open streams cost one Redis connection per process.

## Payments

`POST /api/payments/webhook` with `X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`.

| Case | Result |
|---|---|
| Valid, new event | 200; order PAID (accepted at once for auto-accept restaurants) |
| Wrong signature, or body changed after signing | `400 INVALID_SIGNATURE` (constant-time comparison) |
| Timestamp more than 5 minutes off | `400 STALE_WEBHOOK`: a captured old request cannot be replayed |
| The same event id again, within the 5 minutes | 200 with `"duplicate": true`; nothing changes |
| Missing or malformed header | `400 MALFORMED_SIGNATURE` |
| Amount missing, negative, not a number, absurdly large, or with more than two decimals (99.999 is not 100) | `400 INVALID_PAYLOAD`: we never assume how much was paid |
| Amount below the order total | order marked UNDERPAID, not accepted; a second payment for the rest completes it |
| The same event id for a different payment (other order, amount or type) | `409 EVENT_ID_REUSED`: calling it a duplicate would lose that payment without a word |
| Paid twice, or more than the total | order stays PAID and goes on; the extra shows as its `refund_due` |
| Payment for a cancelled order | order marked REFUND_DUE, `refund_due` is everything they paid |

The event id is inserted (`ON CONFLICT DO NOTHING`) in the same transaction that updates the order, so an event
takes effect exactly once even when copies arrive at the same moment. A duplicate gets 200 rather than an error,
because an error would make a real provider retry forever. A restaurant cannot accept an unpaid order
(`409 PAYMENT_REQUIRED`). Every payment is added to the order's `amount_paid`; what we owe back is counted at
`GET /api/ops/overview` and listed by `GET /api/orders?refund_due=true`. `POST /api/payments/mock/pay` (test mode) signs a real event and sends it through
the same path, handy from `/docs`.

## AI support and delay reasons

`POST /api/support/ask` with `{"order_id": "...", "question": "Why is it late?"}`. Claude (Opus 5.5, low effort,
server-side refusal fallback on) answers through five tools: `get_order_status`, `get_rider_location`, `get_eta`,
`get_delay_analysis` and `get_dispatch_history` (how many riders were asked, did not answer or declined). An answer reaches the customer only if it survives every check:

1. The tools are bound to the one order the caller may see. The model cannot name another order, so a question
   like "show me order X" cannot leak data.
2. An answer given without looking the order up is not used: the model is asked once more, then the fallback answers.
3. Claude has to state its facts in fixed fields (status, rider assigned, ETA, late or not, delay reasons), and code
   compares each one with the database.
4. Every number in the reply must appear in the tool data.
5. A second, small model (Haiku 5.5) compares the wording with the same data. Code can compare numbers, but not notice
   that "it just left the kitchen" is untrue. `scripts/eval_support.py` measures how well it does on labelled sentences.

If any check fails or cannot be made, or Claude is unavailable (no key, timeout, rate limit, refusal), the customer gets
a plain answer built from the same data, with `"source": "fallback"`. That one fits the question too, and answers every
part of it: "can I cancel and get my money back?" is told whether they still can, and how much comes back. "I never
received it!" gets an apology and what our records show, not a cheerful "delivered". The words of the question only choose
which facts are told, so "it was delivered, right?" gets "No, not yet" for as long as that is true.

The `status` field always comes from the database, and `evidence` holds what every tool returned, so anybody can check
the answer against it.

**Delay classification for ops** (`GET /api/ops/delays`, also used by the `get_delay_analysis` tool) works from
real timestamps and events, and every reason carries its evidence: PAYMENT_PENDING,
RESTAURANT_CONFIRMATION_DELAY, KITCHEN_DELAY, NO_RIDER_NEARBY, WAITING_FOR_RIDER_ANSWER, RIDERS_NOT_ACCEPTING,
ASSIGNMENT_DELAY, RIDER_OFFLINE, RIDER_REASSIGNED, RIDER_FAR_FROM_RESTAURANT, RIDER_STATIONARY, SLOW_PICKUP, SLOW_TRAFFIC, SLOW_RIDE,
HIGH_DEMAND, LONG_DISTANCE. Each part of a delivery that is over (payment, confirmation, kitchen, finding a rider,
collecting, the ride) is compared with the time our promise allowed for it, so **every late delivery has a main cause**:
the part that overran the most. Each reason says whether it is `resolved` (history: the kitchen was slow, and the food
is ready now) or going on, and what is true now comes from the latest step: an order that once found no rider and has
an offer open now is "a rider is deciding", not "no rider nearby". The ops view lists open orders by urgency, paid ones
first, then the late deliveries of the last 24 hours (`delivered_late`), and counts both by main cause.
`GET /api/ops/overview` counts every refund we still owe, however old.

## Security, and what happens when something breaks

- **Secrets.** The app is in production mode unless told otherwise, and then refuses to start without a private
  `JWT_SECRET` of at least 32 characters, or with any example password from this repository. The graders' webhook secret is
  public, so it is only accepted together with `EVAL_MODE=true`; otherwise `WEBHOOK_SECRET` must be private too.
- **Admins** come from `ADMIN_EMAIL` / `ADMIN_PASSWORD` only. Neither sign-up nor the test hook can create one. Somebody may
  have changed them because others know the old ones: a new password logs the admin out everywhere, and a new address locks
  the old account.
- **Staying logged in.** An access token cannot be taken back, so a login's ends after 12 hours. A refresh token (30 days, only its
  hash is stored) gets the next one. Each works once; if a used one comes back, somebody copied it, and every token from that
  login stops working. `/api/auth/logout` does the same on purpose. (Tokens of the test hook last seven days.)
- **Logins** are limited per address and per account. The address comes from the one header the host's edge always
  overwrites (`X-Real-IP` on Railway, `CF-Connecting-IP` on Render), never from `X-Forwarded-For`, which anyone can make up.
  Of an IPv6 address only the network counts: every home has 2^64 addresses, and a guesser could take a new one each time.
  Argon2 runs in two threads of its own: 400 sign-ups a second leave `/healthz` at 1 ms.
- **The ops page** holds an admin's token, and shows names that strangers chose when they signed up. It puts data on the
  page as text only, and a Content-Security-Policy allows no script but its own and the map library (pinned by hash),
  and no connection to anywhere else.
- **Requests** over 1 MB are refused before they are read. Every response carries an `X-Request-ID` that is also on every
  log line of that request and in every error body.

| If this happens | Then |
|---|---|
| Redis hangs or is gone, even when the app starts | Orders, payments and status changes still work (the first request waits about 2.5 s, the next ones do not). Pings and tracking answer `503` with `Retry-After`. Dispatch resumes when Redis is back |
| Redis comes back empty | Riders are back with their next ping. Caches and [lost jobs](#what-happens-when-a-job-gets-lost) are rebuilt from Postgres within seconds |
| Redis was away while an order changed, so its cached state is out of date | The reconcile loop compares versions with Postgres (every order changed since its last good run), corrects the cache and tells whoever is watching |
| A worker dies in the middle of a job | Another one finds the order after about 10 s |
| The API crashes between saving READY and queueing the job | A worker finds the order within 3 to 4 s |
| A worker stands still for a while (a paused container, a machine that slept) | It goes on the moment it can, and loses no job: the orders that had to wait get their first offers about 0.2 s later, the slowest after 0.7 s |
| A database connection breaks in the middle of a request | That request gets a `503` with `Retry-After`, never a half-done change, and can be sent again. The next one gets a new connection |
| Every database connection is busy | Requests stand in line, first come, first served, for up to 10 s, then get a `503`, never a half-done change. `/readyz` has a connection of its own: a busy server must not look broken, or a load balancer takes it out |

## Bonus features

- **Rate limiting.** Token buckets in Redis (one Lua script), and in each process's memory while Redis is away, so the
  limits never switch off. Strict where abuse costs something: login and sign-up 20 a minute per address; wrong
  passwords 10 a minute per account from one address and 30 from all of them (only failures count, so a guesser cannot
  lock the owner out); paid AI answers 30 a minute per address and 600 for everyone. Above that support still answers,
  with the plain answer, and only a flood is refused (60 questions a minute per user). Generous on the hot paths, so a load test is never throttled but a runaway client is: location pings 600 a
  minute per rider, orders 1,200 per customer, event streams 600 opened per user. Returns `429 RATE_LIMITED` with
  `Retry-After` and `X-RateLimit-*` headers.
- **Surge-aware assignment.** For each dispatch we compare demand (READY orders waiting within 3 km of the restaurant)
  with supply (riders with a free slot there): normal, busy (up to 2x) or surge (over 2x). Under pressure batching gets a
  bonus, and in a surge the search radius grows from 8 to 12 km. An order that has an open offer is not waiting, and the
  rider who is thinking about it is not free: neither is counted. The level is stored on every offer and shown at
  `GET /api/ops/surge`.
- **Batching 2 orders on one route.** Two orders share a bag when the route planner collects the second on the way and
  it still arrives at most 3 km later than it would alone. The rider app gets the combined stops from
  `GET /api/riders/{id}`: collect, collect, deliver, deliver.

See all three in 15 seconds, on any server in test mode: `python scripts/demo_bonus.py --base-url https://...`

- **Batching:** a second order on the same route goes to the rider who has the first; one the other way does not.
- **Surge:** a rider 10 km away is out of range for one order, and is asked once three are waiting.
- **Rate limiting:** of 80 questions to support at once, 60 are answered and the rest get a `429`; another customer is answered as usual.

## Tests and the load simulator

```bash
docker compose up -d postgres redis
pytest -q          # 450 tests, nearly all against real Postgres and Redis
```

| File | Covers |
|---|---|
| `tests/test_dispatch.py` | nearest rider, a free rider behind 70 full ones, 20 parallel dispatches → 1 offer, 10 parallel accepts → 1 winner, late accept, expiry hand-over, capacity, batching, waiting orders before new ones, serving the queue the moment a rider is free, test runs kept apart, 24 dispatchers on 8 riders without deadlock, 3 workers with doubled accepts, what counts as a surge |
| `tests/test_queue.py` | the queue and its lanes, with real workers: 100 riders coming online do not hold up new orders, one search per new order, one job per order however long the queue, a rider who frees up in the middle of a search, five orders for every rider without a storm of searches, lost jobs, and no false alarm about an order whose offer was just closed, workers that die or stand still |
| `tests/test_route.py` | the route planner and scoring; a second order never delays the first customer by more than 1 km per stop |
| `tests/test_orders.py` | state machine, roles, cancellation rules, 20 concurrent creates with one key → 1 order, prices and menus, the distance limit, unpaid orders, error format |
| `tests/test_payments.py` | forged, tampered, stale, malformed, duplicate, 10 simultaneous deliveries, reused event ids, nonsense amounts, part payments, paying too much, refunds |
| `tests/test_tracking.py` | SSE end to end, falling ETA, also while cooking, a rider who goes silent, lost messages, two orders on one rider, no change missed while connecting, an offer whose message got lost, too many streams, a goodbye before the server restarts, streams that are over or whose token ran out |
| `tests/test_privacy.py` | who may see an order, and when the rider's position and the customer's address stop being shown |
| `tests/test_ops.py` | the start page, the ops page runs nothing a user typed, the public map shows no real people, every online rider is on the admin's map, late orders in the right order, a true reason for every late delivery |
| `tests/test_contract.py` | the API docs: every status an endpoint really answers with is documented, in the documented shape |
| `tests/test_chaos.py` | 300 random actions by everybody, some at the same moment, with every bookkeeping rule checked after each step (`CHAOS_SEED` repeats a run) |
| `tests/test_hostile.py` | absurd input (deep JSON, NaN, NUL), somebody else's things on every endpoint, races between people, the AI bill, lockouts |
| `tests/test_hardening.py` | offline riders, coordinates that are almost a place, what the dispatch numbers count, refunds, limits across processes and without Redis |
| `tests/test_support_matrix.py` | every order state against every kind of question: the plain answers are true, and their numbers are in the data |
| `tests/test_simulator.py` | the simulator fails a run that is incomplete, late, broken or unverified; it opens a broken live connection again, waits longer each time, and notices a customer who was left with something wrong; it sends requests again that died with a killed server, and never those the app itself refused |
| `tests/test_support.py` | each check on Claude's answers, the exact request through the real SDK, the right plain answer for each question, delay reasons |
| `tests/test_sessions.py` | renewing a login, a copied refresh token, a phone that lost the answer, logging out, also in the middle of a renewal, a new admin password or address that ends the old logins |
| `tests/test_watch.py` | one alert when something breaks and one when it is over, also if it comes and goes, alerts that did not arrive, a disk that fills up, paid orders nobody looks at, backups that are too old, a new version whose dispatch worker is broken, metrics |
| `tests/test_security.py`, `test_ratelimit.py` | no admin from outside, published secrets refused, forged and expired tokens, limits that made-up addresses cannot escape, nor a whole IPv6 network |
| `tests/test_resilience.py` | working and starting without Redis, orders that became ready while it was away, lost jobs, a fair line for database connections, also when people give up waiting, connections that break in the middle of a statement, 40,000 ids in one question, oversized bodies, crashes, taking an order back |

`scripts/simulate.py` creates 100 riders who move (time-warped so deliveries finish in a short run), ping,
poll and accept offers (each accept sent twice in parallel; 15% ignored on purpose to exercise the timeout),
pick up and deliver, while orders are placed, paid through signed webhooks and marked ready. Three riders go
silent mid-run. It fails if an order was accepted twice, if a rider ever exceeded capacity, or if **an order was left
waiting while a rider with a free slot was in range**, checked every second. It also fails if the run proves nothing: orders
not created, paid or made ready, placed too slowly, left without a rider, any unexpected error or crash, or results it
could not verify. The report shows the state after exactly 120 s apart from the state after the extra time.

**When a live connection breaks off,** the simulator does what a browser does and opens it again: after half a second, then
later each time, and never all at the same moment. In the end it compares what each customer saw last with how the order
really stands. Somebody who looked at READY while the food was delivered makes the run fail.

`--strict` forgives nothing: every order created and paid before the 120 s are up; 95% of first offers within half a second
and 99% within a second, counting **all orders** and not only those whose first search found a rider; no live connection
broken off, and each one showing a moving rider with an ETA; and a known reason for every order without a rider. The report
also says how busy the simulator itself was, so that a slow test machine is not mistaken for a slow server.

`--expect-interruptions` is for runs in which a server is killed on purpose. Live connections may break off then, and must be
back within 20 s. Nobody knows whether a request that died with the server was done, so it is sent again, as an app does it.
Everything in this API can be sent twice, and the checks show whether anything happened twice.

`python scripts/simulate.py --orders 300 --riders 100 --duration 120 --strict`, **passed** three ways: against everything
a small server runs (`deploy/`: Caddy, the app, Postgres and Redis, sharing two CPUs), against an API with three dedicated
dispatch workers competing for the same jobs (`WORKER_MODE=separate`), and with riders following their live feed instead of
polling (`--listen`). Raw reports are in `reports/`.

| Check | Everything on 2 CPUs | API + 3 dedicated workers | Riders listen |
|---|---|---|---|
| Orders created and paid within 120 s / assigned by the end | 300 / 299 (a rider was still deciding about the last one) | 300 / 300 | 300 / 300 |
| **Orders accepted by two riders** | **0** | **0** | **0** |
| **Riders over capacity** (client and server view) | **0** | **0** | **0** |
| **Orders that waited while a free rider was in range** | **0** | **0** | **0** |
| Food ready to first offer, **all orders**: median / 95% / 99% / slowest | 66 / 165 / 221 / 261 ms | 73 / 158 / 255 / 357 ms | 70 / 180 / 271 / 412 ms |
| Only those whose first search found a rider | 66 / 163 / 221 / 261 ms (296 of 300) | 72 / 148 / 202 / 294 ms (297) | 69 / 142 / 235 / 271 ms (294) |
| First offers after more than a second / orders that never got one | 0 / 0 | 0 / 0 | 0 / 0 |
| Food ready to rider assigned, median | 0.6 s | 0.6 s | 0.1 s |
| Live connections that broke off / customers who saw something wrong at the end | 0 / 0 | 0 / 0 | 0 / 0 |
| Unexpected errors / requests slower than 1 s | 0 / 0 | 0 / 0 | 0 / 0 |

**The laptop was not calm** in these runs of 23 December: other programs used two to five of its sixteen processors all the
time. When it was, the version before needed 45 / 120 ms (median and 95%) for the first column. So both versions ran again
[at the same moment](#the-same-comparison-after-another-review), and the new one was not slower: it was the laptop.

The first offer is the server's work, measured with its own stopwatch until the offer is saved. The simulator works it out
again from the public history of each order, where the saving is not counted, and gets 5 to 50 ms less. What the live feed
changes is how soon a rider learns about an offer: polling riders look every 0.75 s, listening riders hear at once, so the
median order is accepted in 0.1 s instead of 0.6 s. The polling endpoint the brief requires is one indexed query and stays
fast under this load. (Live streams are left out of the slow requests: they stay open for minutes by design.) The slowest
5% of "assigned" take 31 s and more in every setup: those are the orders whose first rider ignored the offer on purpose or
had gone silent, 30 s of waiting for an answer, then the next rider.

`--strict` also judges the machine: on a laptop slowing itself down at 20% battery the first setup failed it, with 283 of
the 300 orders created in time. Even then no order had two riders and no rider was over capacity.

Every first offer also records what started its search (`GET /api/ops/dispatch`): 294 to 297 of the 300 were found by
the search that began when the food was ready; the others by a rider freeing up, or a retry, less than half a second later.
When every rider is full, orders wait for one to free up; the check above makes sure that is the only reason.

Killing two of the three workers in the middle of a run (`docker kill`, on 22 December) left 200 of 200 orders assigned, and
no first offer took longer than 0.1 s.

Measured on a laptop with everything, including the simulator, on the same machine. The app's container used about 420 MB,
all six containers of the server setup together 650 MB.

### With a month of orders, in a rush, and with a server killed

`scripts/fill_history.py` filled a database with a month at 50,000 orders a day: 1.5 million orders, 11.5 million timeline
entries, 4.1 GB. The first two `--strict` runs below had that to work on, with an API and three dispatch workers on four
processors, earlier on 23 December (commit `7efe898`). The last one ran that evening with the present version, on a fresh
database and a busier laptop:

| | Standard load | A rush, while a backup is made | A server dies |
|---|---|---|---|
| What happens | 300 orders in 120 s, 100 riders | 600 orders in 120 s, 400 riders. That is 5 a second; if half of a day's 50,000 orders come between 19:00 and 23:00, the city has 2. The hourly backup runs from beginning to end | The standard load on two API servers behind a load balancer. Halfway, one of them and one of the three workers are killed (`docker kill`) |
| Orders created, paid and assigned | 300 of 300 | 600 of 600 | 300 of 300 |
| **Accepted by two riders / riders over capacity / waited while a free rider was in range** | **0 / 0 / 0** | **0 / 0 / 0** | **0 / 0 / 0** |
| Food ready to first offer, all orders: median / 95% / 99% / slowest | 59 / 136 / 228 / 400 ms (median and 95% with an empty database that day: 48 / 113 and 62 / 142) | 216 / 418 / 690 / 1,292 ms | 58 / 114 / 176 / 278 ms |
| Unexpected errors | 0 | 0 | 0. Six requests died with the server, two of them about orders. They were sent again, and nothing happened twice. Three live connections broke off, and were back after 0.8 s at the latest |
| Requests slower than 1 s | 0 | 5 | 0 |

With that month in the database, and 50,000 of the orders in the last 24 hours, every admin page answers in 7 to 200 ms
(median); the first look after a restart took up to 3.4 s. The rush found two things that were wrong, and both are fixed:

1. **A backup at full speed held up the whole app.** It keeps one processor busy inside PostgreSQL, and in the rush 1,450
   requests took longer than a second, nearly all in the 73 s of the backup. Hourly backups are made slowly now, and with
   zstd, which needs a fifth of gzip's processor time.
2. **"At most two API processes" was too few for four processors.** Both were full while the other processors had nothing
   to do, and with a backup on top 4 requests failed. There is one per processor now, up to four.

With four full processors this is about what one such server can do. It needs a second one before the city grows further.
Raw reports: `month-*.json` and `app-server-killed.json` in `reports/`. (The rush took two simulators with half of the load
each, because one alone was the slowest part.)

### More orders than the server can take

450 orders in 40 s, about six times that evening, with 250 riders polling and pinging, on two processors for everything:
far too much, on purpose. The same version ran twice at the same time, and the only difference is who gets a database
connection that comes back. Three runs; in the second the two sides swapped processors.

| | The pool's usual queue | First come, first served |
|---|---|---|
| Orders created, of 450 | 419 / 396 / 400 | **450 / 450 / 450** |
| Requests that failed, with a `503` after 10 s in the line | 432 / 704 / 694 | **0 / 0 / 25** |
| Food ready to first offer, median | 356 / 389 / 492 ms | 373 / 551 / 552 ms |
| Accepted by two riders, riders over capacity | 0 | 0 |

In Python's own queue a newcomer can take the connection before the request that waited longest has woken up, and that
one goes to the back of the line: up to 148 connections went past a single request. Now the connection is handed over
(`FirstComeFirstServed` in `app/core/db.py`). The price is that everybody waits: 6,242 answers took longer than a second in
the second run, instead of 2,499. This was a laptop on battery, nearly empty and slower still in the third run, so compare the
columns, not the milliseconds with other tables. Raw numbers: `reports/rush-first-come-first-served.json`.

### Before and after: what held up new orders

An outside review reported first offers after up to half a minute, and blamed the riders who come online: each of them
searched for the same new orders again. To find out, the version before (commit `b9bc6fb`) and this one ran at the same
time under the same load: 100 moving riders pinging every 5 s, 300 orders in 120 s, 15% of the offers ignored on purpose,
two dispatch workers, and for each version a fresh database and two CPUs for everything. PostgreSQL was asked for the
times and for the rules (one rider per order, nobody over capacity, nothing accepted late, everything delivered ...), not
the app. Medians of three runs; the left-behind orders are one run each. All numbers:
[`reports/dispatch-before-after.json`](reports/dispatch-before-after.json).

| | Before | After |
|---|---|---|
| **Standard load**: food ready to first offer, median / 95% / 99% / longest | 39 / 106 / 177 / 201 ms | 41 / 97 / 168 / 225 ms |
| Searches that led to no offer (about 350 did) | 59 | 2 |
| **The same load, but eight times both workers stand still for 3 s while all 100 riders come online**: orders that had to wait for the workers, counted from when these went on | 1,372 / 1,805 / 2,022 / 2,022 ms | 202 / 552 / 632 / 632 ms |
| All other orders in these runs | 52 / 942 / 1,478 / 1,734 ms | 42 / 116 / 190 / 348 ms |
| Searches that led to no offer | 1,418 | 13 |
| **300 orders that nobody can take**, left behind by earlier tests, then new ones as in the standard load | 177 / 684 / 1,009 / 1,056 ms | 45 / 107 / 134 / 232 ms |
| **600** of them | 20,729 / 38,800 / 41,854 / 43,576 ms | 86 / 253 / 300 / 350 ms |
| **900** of them | 23,245 / 42,569 / 43,622 / 43,934 ms; 31 of the 150 got none in time | 134 / 369 / 824 / 1,056 ms |
| **One moment, the review's own case**: workers stopped, 100 riders come online, 10 orders become ready. First / last offer after the workers go on | 1,260 / 2,203 ms | 263 / 631 ms |
| Searches for these 10 orders | 144 | 10 |
| **Full runs together**: orders delivered; rules broken, of the twelve | 1,800 of 1,800; 0 | 1,800 of 1,800; 0 |

Under the standard load nothing was slow before, and nothing is now. Three things did hold up new orders:

1. **Orders that nobody can take.** Each was searched for again every ten seconds, on the same queue as the new ones.
   With 600 of them the old version could no longer keep up, and new orders waited 20 to 40 s. This is the only way we
   found to get first offers as late as in the review. (How late depends on when it falls behind: an earlier run gave 8 s
   instead of 39 s.) Repeated looks have a slow lane now, where a cheap glance comes first.
2. **Riders who came online searched for orders that had a job of their own.** The review was right about this: whenever
   orders were waiting, a hundred riders started more than a thousand searches, and everybody else's orders waited behind
   those. Riders leave new orders alone now, and have a lane beside the queue.
3. **A worker that stood still lost jobs, and slept for one more second afterwards.** It stops while it waits for the next
   job, Redis hands one over, and the answer is never read. All the extra searches had hidden this. With those gone, the
   lost orders waited 8 s, until the test with the stopped workers found it. Now the worker asks for what it was given.

What remains: when riders are really short, an order needs at least two searches, its own first one and the one that finds
a rider who came free. In a test with 40 orders for 4 riders it was 110 searches (before: up to 160). Looking at orders
nobody can take still costs CPU time: with 900 of them the workers used 2.3 times as much as with 300. If a worker dies
with a job, the order waits about 10 s. And all of this was measured on one laptop.

### The same comparison after another review

The next review, on 23 December, tried commit `7efe898`. In its own case, the last one in the table above, the first offer took
0.5 s and the last one a second: more than it should. So the two versions ran side by side again, in the same way:

| | Before | After |
|---|---|---|
| **Standard load**: food ready to first offer, median / 95% / 99% / longest | 67 / 150 / 217 / 327 ms | 60 / 131 / 218 / 373 ms |
| **The review's own case**, ten rounds each: first / last offer after the workers go on | 241 / 494 ms | 146 / 354 ms |
| The same with workers that had only just been started | 320 / 646 ms | 224 / 578 ms |
| **Eight pauses of 3 s during the load**: orders that had to wait for the workers, two runs each | 357 / 1,095 / 1,191 / 1,191 ms, 526 / 1,026 / 1,765 / 1,765 ms | 510 / 982 / 1,102 / 1,102 ms, 484 / 1,257 / 1,415 / 1,415 ms |
| **600 orders that nobody can take**, then new ones | 139 / 608 / 1,016 / 1,128 ms | 113 / 526 / 1,264 / 1,293 ms |
| Processor time of the workers in that run | 94 s | 71 s |
| **One search**, with 1,000 / 10,000 riders in range | 31 / 432 ms | 12 / 115 ms |
| **The admin's map**, with 1,000 / 10,000 riders | 178 / 1,496 ms | 30 / 272 ms |
| **Full runs together**: orders delivered; rules broken | 900 of 900; 0 | 1,200 of 1,200; 0 |

Two things had held up the workers, and both are gone:

1. **Redis's answers were taken apart in Python, value by value.** With 1,000 riders in range that kept a worker busy for 28 ms
   in every search. Who is near comes as one text now, and that takes 6. Redis needs longer to pack it (6 ms instead of 3) and
   does nothing else meanwhile, so the script asks no question per rider.
2. **Every new database connection stopped to ask PostgreSQL what a `uuid[]` is**: 25 ms, and 115 ms when twelve open at
   once. Ids go as text now. (The first form of that query was as quick in every load run, and took over twelve seconds for
   10,000 riders once PostgreSQL had planned it for an empty table. [Why it looks as it does](docs/DISPATCH.md).)

What did not get better: orders that pile up in a pause wait as long as before, and the runs differ more than the versions do.
Ten and more of them become due at the same moment, on two processors that also run the API, PostgreSQL and Redis. The laptop
was busier than on the day before, so compare the columns with each other and not with the table above: the version of 22
December, run beside today's, now needs 553 / 920 / 1,011 / 1,011 ms where that table says 202 / 552 / 632 / 632, and today's
needs 433 / 776 / 939 / 939. All numbers: [`reports/dispatch-second-comparison.json`](reports/dispatch-second-comparison.json).

## Deployment

**One small server, everything on it** (`deploy/`): any Ubuntu machine with 2 CPUs and 4 GB, for example a free one from a
cloud's trial or student credit. (`deploy/azure.sh`, run in the Azure Cloud Shell, creates one from an Azure for Students
credit.) Allow ports 80 and 443 in the cloud's firewall, point a free [DuckDNS](https://www.duckdns.org) name at its
address, then on the server:

```bash
curl -fsSL https://raw.githubusercontent.com/Prathamcodin/tomato-dispatch/main/deploy/setup.sh -o setup.sh
sudo bash setup.sh
```

It installs Docker, asks for the address, an admin email, (optionally) an Anthropic key and whether to send alerts to your
phone, creates every other secret on the server, and starts Caddy (which gets and renews the HTTPS certificate), the app,
Postgres and Redis. Only ports 80 and 443 are open; all of it restarts by itself after a crash or a reboot. Run it again to
update to the newest version; the settings are kept.

The image runs migrations (one instance at a time, and again if they meet a query of the version still running), then the
API and the dispatch worker, each in its own process. (Inside the API's process, matching would wait in line behind every
request: a busy API would mean late offers.)

**Railway or Render** work too: one Docker service from this repo plus their Postgres and Redis, and the variables
`JWT_SECRET`, `ADMIN_EMAIL`, `ADMIN_PASSWORD`, `EVAL_MODE=true` for the graders and `ANTHROPIC_API_KEY` (`DATABASE_URL`
and `REDIS_URL` come from the two databases; `postgres://` URLs are converted). Use an instance with at least one full CPU
that does not sleep, because the dispatch worker and live tracking must always be on.

## Running it: backups, alerts, updates

| | |
|---|---|
| **Backups** | Every hour, kept for a day, and one a day for a week. Every night the newest is really restored beside the live database and counted. They are made slowly, so that orders do not notice, and can never fill the disk. With `BACKUP_UPLOAD_URL` each is copied to an Azure container too |
| **Alerts** | A watchdog in a container of its own looks every 30 s: stores, API, dispatch worker, a slow queue, paid orders that nobody accepts or carries, broken safety rules, server errors, old backups, a full disk. It sends a message to a phone (ntfy), Slack or Discord, once when it starts and once when it is over. `HEARTBEAT_URL` covers the case that the whole server is gone |
| **Updates** | `sudo tomato update`: backup, build, start the new version beside the old one, and send everybody over when its API and its dispatch worker both work. During a load run of 500 orders no request failed ([report](reports/update-during-load.json)); half of the first offers came within 0.22 s, 95% within 1.4 s, the slowest after 3.8 s. Simply replacing the app had cost 454 requests. Nobody meets a version that does not come up, and an update that is cut off in the middle does no harm. `sudo tomato rollback` goes back later |
| **Rehearsed** | `deploy/drill.sh` does all of it on throwaway containers, on every push: it lets the disk get nearly full, deletes every order and restores them, installs a version whose dispatch worker is broken and which had already changed the database, cuts an update off in the middle, asks the app twice a second during every update whether it is still there, and stops it to see whether the message arrives |

What to do about each alert, how to restore, and what to enlarge first: [docs/RUNBOOK.md](docs/RUNBOOK.md). The limit of one
server stays: if its disk dies, up to an hour of orders is lost, and while it is down, so is everything. A real city needs a
managed PostgreSQL with a standby and a second app server; the code is ready for both.

## How AI was used

The code, the tests and the documents here were written with Claude Code, an AI coding agent. I decided what gets built and
what does not, and had a second AI model review the result again and again. A change counted as done when it had been tried,
not when it looked right: against real Postgres and Redis, under load, and with the version before running beside it.

| Day | What AI did | Where it was wrong, and what found it |
|---|---|---|
| **21 Dec** | A first version of everything the brief asks for. Then prices from menus, private secrets, the checks on AI answers | Dispatch looked at the nearest 60 riders only, full ones included, so 40 of 100 riders never got an order. The README blamed the orders left over on full riders, without having checked. **A load run** found it. **A review** found that the ops page ran names as HTML, and that a customer could still see the rider after the delivery |
| **22 Dec** | A dispatch worker of its own with a stopwatch for every stage, plain answers that fit the question, the public map, the server setup | `{"delivery_window": [12, 14]}` was taken for a place on the map (**a review**). Riders who came online searched for orders that had a job already, and orders nobody can take stood in front of new ones, so first offers took up to half a minute (**a review** saw it, and **runs of both versions side by side** showed the reasons) |
| **23 Dec** | Logins that renew themselves, backups, alerts, updates without a break, runs with a month of orders and with a server killed. The start page | A backup at full speed held up the whole app (**a load run**). The simulator left a live connection closed after a break, and the latency it printed left out the slowest orders (**a review**). A new query took over 20 s with old table statistics (**the test suite** hung, and has a test for it now). The safety net took orders for lost whose offer had just been closed (**a run with a killed server**) |

**What no AI decides in this system:** who gets an order, what was paid, what status an order has, and when the food will come.
That is ordinary code. Claude only puts into words what the database says, and only answers that pass
[five checks](#ai-support-and-delay-reasons) reach a customer.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | local compose | Postgres URL |
| `REDIS_URL` | local compose | Redis URL |
| `ENVIRONMENT` | `production` | `development` allows the example secrets (docker compose sets it) |
| `JWT_SECRET` | none | **Required in production**: at least 32 random characters |
| `WEBHOOK_SECRET` | `whsec_aiopen_r2_test` | HMAC secret for payment webhooks. **Must be private (32+ characters) in production unless `EVAL_MODE=true`** |
| `EVAL_MODE` | `false` | Test mode: `POST /api/eval/actors`, the mock payment helper, the public live map, and the start page's demo |
| `WORKER_MODE` | the image: its own process; otherwise `embedded` | `embedded` (inside the API), `separate` (run `python -m app.worker`) or `off` |
| `ANTHROPIC_API_KEY` | unset | Enables Claude for `/api/support/ask`; without it, the fallback answers |
| `SUPPORT_MODEL`, `SUPPORT_JUDGE_MODEL` | `claude-opus-5-5`, `claude-haiku-5-5` | Who answers, and who checks the wording |
| `SUPPORT_AI_PER_ADDRESS_PER_MINUTE`, `SUPPORT_AI_PER_MINUTE` | 30, 600 | Paid AI answers per address and for everybody; above that the plain answer is given |
| `JWT_TTL_SECONDS`, `REFRESH_TTL_DAYS` | 43200 (12 h), 30 | How long an access token and a refresh token last |
| `ALERT_URL`, `HEARTBEAT_URL`, `METRICS_TOKEN` | unset | Where problems are sent; what is called while all is well; who may read `/metrics` besides admins |
| `BACKUP_UPLOAD_URL`, `BACKUP_EVERY_MINUTES`, `BACKUP_MB_PER_SECOND` | unset, 60, 2 | Where backups are copied to; how often and how fast they are made (`deploy/`) |
| `OFFER_TIMEOUT_SECONDS` | 30 | How long a rider has to accept |
| `RIDER_REOFFER_COOLDOWN_SECONDS` | 60 | How long a rider who let an order go is not asked about it again |
| `RIDER_OFFLINE_AFTER_SECONDS` | 60 | Silence before a rider goes offline |
| `UNPAID_ORDER_TIMEOUT_MINUTES` | 30 | When an order that is not paid for is cancelled |
| `MAX_DELIVERY_KM` | 15 | How far from the restaurant we deliver, in a straight line |
| `DISPATCH_RADIUS_KM` | 8 | Search radius (×1.5 in a surge) |
| `RATE_LIMIT_ENABLED` | `true` | Turn rate limiting off for local load tests if needed |
| `CLIENT_IP_HEADER` | detected on Railway and Render | The header with the caller's address that your proxy always overwrites |
| `WEB_CONCURRENCY` | one per CPU, at most 4 | API processes in the image, about 130 MB each |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | unset | The admin account, created or updated on startup. A new password ends its logins, a new address locks the account before |
