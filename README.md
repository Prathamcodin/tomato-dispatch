# Tomato: food-delivery dispatch backend

Orders, payments, rider locations, dispatch, live tracking and AI support for a city doing 50,000 orders a day.
When food is ready, the nearest free rider gets a 30-second offer; if they don't take it, the next rider does.
No order ever goes to two riders, no rider ever carries more than they can, and the customer watches the
rider move with an ETA that updates on every ping.

- **API docs:** `/docs` (Swagger) and `/redoc`
- **Live map:** `/live` (test mode, no login) shows test riders moving, their loads and open orders, without names or ids;
  run the simulator to watch it
- **Ops map:** `/ops` shows riders moving, their loads, open orders and the two safety counters
  (orders accepted twice, riders over capacity) for everybody, updating every 2 s. Log in as admin.
- **Stack:** Python 3.12, FastAPI, PostgreSQL 16 (SQLAlchemy 2 async, Alembic), Redis 7 (GEO, Streams, pub/sub), Claude for AI support
- **One deployable** with clear modules; the dispatch worker can run inside the API process or as separate processes

## Contents

- [Quick start](#quick-start)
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
- [Configuration](#configuration)

## Quick start

```bash
docker compose up --build
# API on http://localhost:8000, docs at http://localhost:8000/docs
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

## Architecture

```mermaid
flowchart LR
    C[Customer app] -->|REST| API
    R[Restaurant app] -->|REST| API
    D[Rider app] -->|pings every 5 s, accept| API
    P[Payment provider] -->|signed webhook| API
    C -.->|SSE /track| GW

    subgraph API process
      API[FastAPI: orders, payments, riders, support, ops]
      GW[Realtime gateway: one Redis subscription per process]
    end

    API -->|transactions, row locks| PG[(PostgreSQL)]
    API -->|GEOADD, last seen, track cache| RD[(Redis)]
    API -->|XADD dispatch job when READY| RD
    W[Dispatch worker x N] -->|XREADGROUP| RD
    W -->|lock order, lock rider, create offer| PG
    W -->|GEOSEARCH nearest online riders| RD
    API -->|PUBLISH rt:order:id| RD
    RD -->|pattern subscription| GW
    API -->|tool calls| AI[Claude]
```

| Module | What it owns |
|---|---|
| `app/orders` | Order API, state machine with role rules, idempotent creation, pricing, timeline |
| `app/restaurants` | Menus. Once a restaurant has one, prices come from it and nowhere else |
| `app/payments` | Webhook signature check, replay protection, idempotent processing, mock provider |
| `app/riders` | Location pings (Redis GEO, one Lua script per ping), offers, accept and decline |
| `app/dispatch` | Queue (Redis Streams), matching engine, route planner, scoring (surge, batching, fairness), worker loops |
| `app/tracking` | Realtime gateway (SSE fan-out), tracking state cache, ETA model |
| `app/support` | AI support (Claude tool loop, answer checks, fallback), delay classification |
| `app/ops` | Public live map (test mode) and admin views: live overview with safety invariants, delays, riders, surge; taking an order back |
| `app/eval` | The graders' test hook, mounted only when `EVAL_MODE=true` |

Where state lives: **Postgres** holds everything that must be correct (orders, offers, riders' loads,
payments, idempotency keys, the event timeline). **Redis** holds everything that is fast and replaceable:
rider positions, last-seen times, the dispatch queue, per-order tracking caches, realtime channels and rate
limit buckets. If Redis loses data, the worker's reconcile loop rebuilds what matters from Postgres.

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
| `POST /api/orders` | customer | Place an order. The `Idempotency-Key` header is required (`422` without it); a repeat returns the same order (`Idempotent-Replayed: true`) |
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
| `GET /api/ops/overview`, `/delays`, `/riders`, `/orders`, `/surge`, `/dispatch` | admin | Live numbers, delay reasons, map data, surge, how long each stage of dispatch takes |
| `GET /api/live/map` | anyone (test mode only) | What `/live` shows: test riders and orders, no ids or names |
| `POST /api/ops/orders/{id}/take-back` | admin | Take an accepted order back from a rider who cannot collect it |
| `POST /api/auth/register`, `/login`, `GET /api/auth/me` | anyone | Accounts and tokens |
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

1. When an order becomes READY, a job goes onto a **Redis Stream**. A consumer group hands each job to one
   worker at a time; a job a dead worker never acknowledged is claimed by another worker after 60 s.
2. The worker asks Redis for the online riders around the restaurant (**`GEOSEARCH`**): everyone within 3 km, then
   everyone within 8 km if somebody further out could still be the better choice. There is no "nearest N" cut-off:
   the nearest riders may all be full, and the free one stands just behind them.
3. In one Postgres transaction it **locks the order row** (`FOR NO KEY UPDATE SKIP LOCKED`), keeps the riders who have
   a free slot and were not just asked about this order, and ranks them (see below). It **locks the best rider's
   row**, re-checks `active_orders + open offers < capacity`, and creates an offer that expires in 30 s by the
   **database clock**.
4. The rider accepts in one transaction. If 30 s pass, the expiry sweeper (every 0.5 s) closes the offer and the order
   goes to the next rider at once.
5. **A rider who gets a free slot is a job too.** Delivering, declining, letting an offer go or coming online puts
   "find work for this rider" on the stream, so a waiting order is served that moment. Retries (2 s, backing off to
   10 s, and after five minutes slowly to 2 min) only cover what no event announces, such as a rider riding into range.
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
`dispatch` (finding a rider), `closed`.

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
a plain answer built from the same data, with `"source": "fallback"`. That one fits the question too: where, when, why
late, has it arrived, why no rider has accepted, payment, refund, somebody else's order. The words of the question only
choose which facts are told, so "it was delivered, right?" gets "No, not yet" for as long as that is true.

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
- **Admins** come from `ADMIN_EMAIL` / `ADMIN_PASSWORD` only. Neither sign-up nor the test hook can create one.
- **Logins** are limited per address and per account. The address comes from the one header the host's edge always
  overwrites (`X-Real-IP` on Railway, `CF-Connecting-IP` on Render), never from `X-Forwarded-For`, which anyone can make up. Argon2 runs in two threads of its own: 400 sign-ups a
  second leave `/healthz` at 1 ms.
- **The ops page** holds an admin's token, and shows names that strangers chose when they signed up. It puts data on the
  page as text only, and a Content-Security-Policy allows no script but its own and the map library (pinned by hash),
  and no connection to anywhere else.
- **Requests** over 1 MB are refused before they are read. Every response carries an `X-Request-ID` that is also on every
  log line of that request and in every error body.

| If this happens | Then |
|---|---|
| Redis hangs or is gone, even when the app starts | Orders, payments and status changes still work (the first request waits about 2.5 s, the next ones do not). Pings and tracking answer `503` with `Retry-After`. Dispatch resumes when Redis is back |
| Redis comes back empty | Dispatching again within a second; caches and lost jobs are rebuilt from Postgres |
| Redis was away while an order changed, so its cached state is out of date | The reconcile loop compares versions with Postgres (every order changed since its last good run), corrects the cache and tells whoever is watching |
| A worker dies in the middle of a job, or the API crashes between saving READY and queueing it | The reconcile loop finds the order within about 20 s |
| Every database connection is busy | Requests wait up to 10 s, then get a `503`, never a half-done change |

## Bonus features

- **Rate limiting.** Token buckets in Redis (one Lua script), and in each process's memory while Redis is away, so the
  limits never switch off. Strict where abuse costs something: login and sign-up 20 a minute per address; wrong
  passwords 10 a minute per account from one address and 30 from all of them (only failures count, so a guesser cannot
  lock the owner out); AI support 20 a minute per user, and paid AI answers 30 a minute per address and 600 for everyone
  (above that the plain answer is given: anybody can make test customers, so a limit per customer alone would not cap
  the bill). Generous on the hot paths, so a load test is never throttled but a runaway client is: location pings 600 a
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
- **Rate limiting:** the 11th question to support at once gets a `429`; another customer is answered as usual.

## Tests and the load simulator

```bash
docker compose up -d postgres redis
pytest -q          # 307 tests, nearly all against real Postgres and Redis
```

| File | Covers |
|---|---|
| `tests/test_dispatch.py` | nearest rider, a free rider behind 70 full ones, 20 parallel dispatches → 1 offer, 10 parallel accepts → 1 winner, late accept, expiry hand-over, capacity, batching, waiting orders before new ones, serving the queue the moment a rider is free, test runs kept apart, 24 dispatchers on 8 riders without deadlock, 3 workers with doubled accepts, what counts as a surge |
| `tests/test_route.py` | the route planner and scoring; a second order never delays the first customer by more than 1 km per stop |
| `tests/test_orders.py` | state machine, roles, cancellation rules, 20 concurrent creates with one key → 1 order, prices and menus, the distance limit, unpaid orders, error format |
| `tests/test_payments.py` | forged, tampered, stale, malformed, duplicate, 10 simultaneous deliveries, reused event ids, nonsense amounts, part payments, paying too much, refunds |
| `tests/test_tracking.py` | SSE end to end, falling ETA, also while cooking, a rider who goes silent, lost messages, two orders on one rider, no change missed while connecting, too many streams |
| `tests/test_privacy.py` | who may see an order, and when the rider's position and the customer's address stop being shown |
| `tests/test_ops.py` | the ops page runs nothing a user typed, the public map shows no real people, late orders in the right order, a true reason for every late delivery |
| `tests/test_contract.py` | the API docs: every status an endpoint really answers with is documented, in the documented shape |
| `tests/test_chaos.py` | 300 random actions by everybody, some at the same moment, with every bookkeeping rule checked after each step (`CHAOS_SEED` repeats a run) |
| `tests/test_hostile.py` | absurd input (deep JSON, NaN, NUL), somebody else's things on every endpoint, races between people, the AI bill, lockouts |
| `tests/test_hardening.py` | offline riders, coordinates that are almost a place, what the dispatch numbers count, refunds, limits across processes and without Redis |
| `tests/test_support_matrix.py` | every order state against every kind of question: the plain answers are true, and their numbers are in the data |
| `tests/test_simulator.py` | the simulator fails a run that is incomplete, late, broken or unverified |
| `tests/test_support.py` | each check on Claude's answers, the exact request through the real SDK, the right plain answer for each question, delay reasons |
| `tests/test_security.py`, `test_ratelimit.py` | no admin from outside, published secrets refused, forged and expired tokens, limits that made-up addresses cannot escape |
| `tests/test_resilience.py` | working and starting without Redis, lost jobs, oversized bodies, crashes, taking an order back |

`scripts/simulate.py` creates 100 riders who move (time-warped so deliveries finish in a short run), ping,
poll and accept offers (each accept sent twice in parallel; 15% ignored on purpose to exercise the timeout),
pick up and deliver, while orders are placed, paid through signed webhooks and marked ready. Three riders go
silent mid-run. It fails if an order was accepted twice, if a rider ever exceeded capacity, or if **an order was left
waiting while a rider with a free slot was in range**, checked every second. It also fails if the run proves nothing: orders
not created, paid or made ready, placed too slowly, left without a rider, any unexpected error or crash, or results it
could not verify. The report shows the state after exactly 120 s apart from the state after the extra time.

`--strict` forgives nothing: every order created and paid before the 120 s are up, 95% of first offers within a second,
every tracking stream showing a moving rider with an ETA, and a known reason for every order without a rider. The report
also says how busy the simulator itself was, so that a slow test machine is not mistaken for a slow server.

`python scripts/simulate.py --orders 300 --riders 100 --duration 120 --strict`, **passed** three ways: against the single
container a host would start (production mode, 2 CPUs), against an API with three dedicated dispatch workers competing
for the same jobs (`WORKER_MODE=separate`), and with riders following their live feed instead of polling (`--listen`,
measured on the version before). Raw reports are in `reports/`.

| Check | One container | API + 3 dedicated workers | Riders listen |
|---|---|---|---|
| Orders created and paid within 120 s / assigned by the end | 300 / 300 | 300 / 300 | 300 / 300 |
| **Orders accepted by two riders** | **0** | **0** | **0** |
| **Riders over capacity** (client and server view) | **0** | **0** | **0** |
| **Orders that waited while a free rider was in range** | **0** | **0** | **0** |
| Food ready to first offer (server), median / p95 | 79 / 460 ms | 67 / 124 ms | 40 / 79 ms |
| Food ready to rider assigned, median (all orders) | 1.2 s | 0.75 s | 0.07 s |
| Unexpected errors | 0 | 0 | 0 |
| Server warnings (requests slower than 1 s) | 16, see below | 0 | 0 |

The first offer is the server's work; the simulator measures it from its side too, under the same names, and the two
agree within about 20 ms. What the live feed changes is how soon a rider learns about an offer: polling riders look every
0.75 s, listening riders hear at once, so the median order is accepted in 0.07 s instead of 0.75 to 1.2 s. The polling endpoint the
brief requires is one indexed query and stays fast under this load. (Live streams are left out of the slow-request row:
they stay open for minutes by design.) In the one-container run the whole laptop stalled once, for 2.7 s by the
simulator's own clock (it measures how late its own timers fire): requests in flight then took over a second, and that
pushed up the p95. The earlier run of the same container gave 70 / 172 ms. The p95 of "assigned" is about 31 s for every setup: those are the orders whose
first rider ignored the offer on purpose or had gone silent, 30 s of waiting for an answer, then the next rider.

Every first offer also records what started its search (`GET /api/ops/dispatch`): 289 to 298 of the 300 were found by
the search that began when the food was ready; the others by a rider freeing up, or a retry, less than a second later.
When every rider is full, orders wait for one to free up; the check above makes sure that is the only reason.

Killing two of the three workers in the middle of a run (`docker kill`) left 200 of 200 orders assigned, and
no first offer took longer than 0.1 s.

Orders that never find a rider do not slow down the others: 130 of them, waiting for hours, cost the container 1% of a
CPU core (it was 16% before retries slowed down with the waiting time).

Measured on a laptop with everything, including the simulator, on the same machine. The container used about 390 MB.

## Deployment

The image runs migrations (one instance at a time, and again if they meet a query of the version still running), then the API and the dispatch worker, each in its own
process, so one service plus managed Postgres and Redis is enough. (Inside the API's process, matching would wait in line
behind every request: a busy API would mean late offers.) 512 MB of memory is enough.

**Railway:** create a project from this repo, add PostgreSQL and Redis, and set `JWT_SECRET`, `ADMIN_EMAIL`,
`ADMIN_PASSWORD`, `EVAL_MODE=true` for the graders, and `ANTHROPIC_API_KEY` (`DATABASE_URL` and `REDIS_URL` come from the
two databases; `postgres://` URLs are converted automatically). **Render:** a Docker web service plus Render Postgres and
Key Value (Redis), same variables. Use an instance that does not sleep, because the dispatch worker and live tracking
must always be on.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | local compose | Postgres URL |
| `REDIS_URL` | local compose | Redis URL |
| `ENVIRONMENT` | `production` | `development` allows the example secrets (docker compose sets it) |
| `JWT_SECRET` | none | **Required in production**: at least 32 random characters |
| `WEBHOOK_SECRET` | `whsec_aiopen_r2_test` | HMAC secret for payment webhooks. **Must be private (32+ characters) in production unless `EVAL_MODE=true`** |
| `EVAL_MODE` | `false` | Mounts `POST /api/eval/actors`, the mock payment helper and the public live map |
| `WORKER_MODE` | the image: its own process; otherwise `embedded` | `embedded` (inside the API), `separate` (run `python -m app.worker`) or `off` |
| `ANTHROPIC_API_KEY` | unset | Enables Claude for `/api/support/ask`; without it, the fallback answers |
| `SUPPORT_MODEL`, `SUPPORT_JUDGE_MODEL` | `claude-opus-5-5`, `claude-haiku-5-5` | Who answers, and who checks the wording |
| `SUPPORT_AI_PER_ADDRESS_PER_MINUTE`, `SUPPORT_AI_PER_MINUTE` | 30, 600 | Paid AI answers per address and for everybody; above that the plain answer is given |
| `OFFER_TIMEOUT_SECONDS` | 30 | How long a rider has to accept |
| `RIDER_REOFFER_COOLDOWN_SECONDS` | 60 | How long a rider who let an order go is not asked about it again |
| `RIDER_OFFLINE_AFTER_SECONDS` | 60 | Silence before a rider goes offline |
| `UNPAID_ORDER_TIMEOUT_MINUTES` | 30 | When an order that is not paid for is cancelled |
| `MAX_DELIVERY_KM` | 15 | How far from the restaurant we deliver, in a straight line |
| `DISPATCH_RADIUS_KM` | 8 | Search radius (×1.5 in a surge) |
| `RATE_LIMIT_ENABLED` | `true` | Turn rate limiting off for local load tests if needed |
| `CLIENT_IP_HEADER` | detected on Railway and Render | The header with the caller's address that your proxy always overwrites |
| `WEB_CONCURRENCY` | one per CPU, at most 2 | API processes in the image |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | unset | The admin account, created or updated on startup |
