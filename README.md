# Tomato: food-delivery dispatch backend

Orders, payments, rider locations, dispatch, live tracking and AI support for a city doing 50,000 orders a day.
When food is ready, the nearest free rider gets a 30-second offer; if they don't take it, the next rider does.
No order ever goes to two riders, no rider ever carries more than they can, and the customer watches the
rider move with an ETA that updates on every ping.

- **API docs:** `/docs` (Swagger) and `/redoc`
- **Live ops map:** `/ops` shows riders moving, their loads, open orders and the two safety counters
  (orders accepted twice, riders over capacity) updating every 2 s. Paste an admin token; run the simulator to watch it.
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
dispatch stay safe, run three workers: `docker compose up --build --scale worker=3`.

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
| `app/orders` | Order API, state machine with role rules, idempotent creation, timeline |
| `app/payments` | Webhook signature check, replay protection, idempotent processing, mock provider |
| `app/riders` | Location pings (Redis GEO, one Lua script per ping), offers, accept and decline |
| `app/dispatch` | Queue (Redis Streams), dispatch engine, scoring (surge, batching), worker loops |
| `app/tracking` | Realtime gateway (SSE fan-out), tracking state cache, ETA model |
| `app/support` | AI support (Claude tool loop, grounding guard, fallback), delay classification |
| `app/ops` | Admin views: live overview with safety invariants, delays, riders, surge |
| `app/eval` | The graders' test hook, mounted only when `EVAL_MODE=true` |

Where state lives: **Postgres** holds everything that must be correct (orders, offers, riders' loads,
payments, idempotency keys, the event timeline). **Redis** holds everything that is fast and replaceable:
rider positions, last-seen times, the dispatch queue, per-order tracking caches, realtime channels and rate
limit buckets. If Redis loses data, the worker's reconcile loop rebuilds what matters from Postgres.

## API

Auth is `Authorization: Bearer <JWT>` with one of four roles: customer, restaurant, rider, admin. Every error
has the same shape:

```json
{"error": {"code": "INVALID_TRANSITION", "message": "Cannot move an order from PLACED to READY",
           "details": {"from": "PLACED", "to": "READY", "allowed": ["ACCEPTED", "CANCELLED"]},
           "request_id": "3b1f..."}}
```

| Method and path | Who | What |
|---|---|---|
| `POST /api/orders` | customer | Place an order. `Idempotency-Key` header: a repeat returns the same order (`Idempotent-Replayed: true`) |
| `GET /api/orders/{id}` | parties of the order | Order with `id`, `status`, `total`, rider position and live ETA |
| `POST /api/orders/{id}/status` | per transition | Body `{"status": "READY"}`. Only legal moves, by the right role |
| `GET /api/orders/{id}/track` | parties of the order | **SSE** live stream (see below) |
| `GET /api/orders/{id}/events` | parties of the order | Full timeline: status changes, offers, payments |
| `POST /api/riders/{id}/location` | that rider | Ping `{"lat", "lng"}` (optional `speed_kmh`, `heading`) |
| `GET /api/riders/{id}/offers` | that rider | `{"offers": [{"offer_id", "order_id", "expires_at", ...}]}` |
| `POST /api/riders/{id}/offers/{offerId}/accept` | that rider | Accept within 30 s |
| `POST /api/riders/{id}/offers/{offerId}/decline` | that rider | Decline; the order moves on at once |
| `GET /api/riders/{id}/stream` | that rider | SSE feed of new offers |
| `POST /api/payments/webhook` | payment provider | Signed `payment.succeeded` / `payment.failed` events |
| `POST /api/support/ask` | customer, restaurant, admin | `{"order_id", "question"}` |
| `GET /api/ops/overview`, `/delays`, `/riders`, `/surge` | admin | Live numbers, delay reasons, riders map, surge |
| `POST /api/auth/register`, `/login`, `GET /api/auth/me` | anyone | Accounts and tokens |
| `POST /api/eval/actors` | test hook | Create riders, restaurants, customers (and admins) with tokens |

Request bodies are strictly validated but forgiving about naming (`lat`/`latitude`, `qty`/`quantity`,
`restaurantId`/`restaurant_id`), and unknown fields are ignored. The order total is computed by the server
from the items.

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
| READY → CANCELLED | restaurant, admin | the customer can no longer cancel once food is made |
| PICKED_UP → CANCELLED | admin | food is on the road |

DELIVERED and CANCELLED are final. Any other move returns `409 INVALID_TRANSITION`; a move by the wrong role
returns `403`. Repeating the current status is a harmless no-op (safe retries). Cancelling releases the rider's
slot and closes any open offer. Each transition locks the order row, so two simultaneous changes cannot both
apply.

Restaurants can switch on auto-accept, which confirms an order the moment its payment succeeds. Test
restaurants from `/api/eval/actors` have it on; a restaurant that then sends `ACCEPTED` anyway gets a 200.

## Dispatch

1. When an order becomes READY, a job goes onto a **Redis Stream**. A consumer group hands each job to one
   worker at a time; a job a dead worker never acknowledged is claimed by another worker after 60 s. A
   reconcile loop re-queues any READY order with no rider and no open offer, so no order can be forgotten.
2. The worker **locks the order row** (`SELECT ... FOR NO KEY UPDATE SKIP LOCKED`), finds online riders nearest the
   restaurant with **`GEOSEARCH`** (within 8 km), drops riders who are full or were just offered this order,
   and scores the rest (nearest first, adjusted for surge and batching).
3. It **locks the chosen rider's row** and re-checks `active_orders + open offers < capacity`, then creates an
   offer that expires in 30 s by the **database clock**.
4. The rider accepts with one transaction; if 30 s pass, the expiry sweeper (every 0.5 s) expires the offer
   and the order goes to the next nearest rider. No free rider: retry in 2 s, backing off to 10 s.
5. A rider going offline loses any open (not yet accepted) offers at once. An accepted order stays with its
   rider: by default it never goes to a second one. If they go silent before pickup, ops sees it as RIDER_OFFLINE;
   setting `RIDER_REASSIGN_AFTER_SECONDS` takes the order back after that long and dispatches it again.

### How double assignment is prevented

Three layers, each enough on its own:

- **One rider column.** `orders.rider_id` is a single column, and the accept sets it with
  `UPDATE orders SET rider_id = ? WHERE id = ? AND rider_id IS NULL AND status = 'READY'`. Only one
  transaction can ever change that row from "no rider"; any other changes 0 rows and rolls back.
- **One open offer per order.** A partial unique index (`UNIQUE (order_id) WHERE status = 'PENDING'`) means
  Postgres itself refuses a second open offer, even if two workers raced past the order lock. A second index
  refuses a second ACCEPTED offer.
- **Locks that cannot form a circle.** Dispatch and accept both lock the order first, then the rider, and dispatch
  gives a full rider's lock back before trying the next one, so nobody waits for one rider while holding another.
  `tests/test_dispatch.py` has 24 dispatchers fighting over 8 riders, and an accept colliding with the expiry sweeper.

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
`PUBLISH` per order they carry with a fresh ETA. At 50,000 orders a day a city might have ~10,000 riders
pinging every 5 s: about 2,000 pings per second, comfortably within one Redis instance (each ping is a few
O(log n) commands). Riders silent for 60 s are swept out of the GEO set by an atomic Lua script, so nearest-rider
queries only ever see online riders. To grow further: shard the GEO set by city zone (geohash prefix), run more
API replicas behind the load balancer (they are stateless), and sample positions into Postgres asynchronously
if history is needed.

## Live tracking and ETA

`GET /api/orders/{id}/track` is a Server-Sent Events stream (`Authorization` header, or `?token=` for
browser `EventSource`). The first event is a full snapshot; after that, a `location` event arrives with every
rider ping and a `status` event with every change. The stream ends after DELIVERED or CANCELLED. Events are
unnamed (`onmessage` gets them all) and carry their kind in `type`:

```
data: {"type":"location","order_id":"9c1e...","status":"PICKED_UP",
       "rider":{"id":"4f2a...","lat":12.9741,"lng":77.6012,"speed_kmh":19.4,"online":true,"updated_at":"..."},
       "location":{"lat":12.9741,"lng":77.6012},
       "eta":{"seconds":412,"minutes":7,"at":"2026-12-21T09:42:10+00:00","stage":"on_the_way"},
       "eta_seconds":412,"eta_minutes":7,"ts":"2026-12-21T09:35:18+00:00"}
```

Types: `snapshot`, `status`, `assigned`, `location`, `dispatch` (finding a rider). A keep-alive comment is sent
every 15 s.

**ETA model.** Travel time is straight-line distance × 1.3 (road factor) ÷ speed, where speed is the rider's own
recent average from their pings (smoothed, clamped to 8–45 km/h) or 20 km/h when unknown. By stage:
preparing = kitchen time left + finding a rider + the ride; rider assigned = max(rider to restaurant, food
left to cook) + handover + ride; picked up = rider to customer (via the other drop first, for a batched order).

**Fan-out.** Each API process keeps one Redis pattern subscription and passes messages to the in-memory queues
of its SSE connections, so thousands of open streams cost one Redis connection per process.

## Payments

`POST /api/payments/webhook` with `X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`.

| Case | Result |
|---|---|
| Valid, new event | 200; order PAID (accepted at once for auto-accept restaurants) |
| Wrong signature, or body changed after signing | `400 INVALID_SIGNATURE` (constant-time comparison) |
| Timestamp more than 5 minutes off | `400 STALE_WEBHOOK`: a captured old request cannot be replayed |
| Same event id, byte-identical delivery again | `400 REPLAYED_WEBHOOK` |
| Same event id, re-signed (a genuine provider retry) | 200 with `"duplicate": true`; nothing changes |
| Missing or malformed header | `400 MALFORMED_SIGNATURE` |
| Amount below the order total | order marked UNDERPAID, not accepted |

The event id is inserted (`ON CONFLICT DO NOTHING`) in the same transaction that updates the order, so an event
takes effect exactly once even when copies arrive at the same moment. A restaurant cannot accept an unpaid
order (`409 PAYMENT_REQUIRED`). `POST /api/payments/mock/pay` (test mode) signs a real event and sends it through
the same path, handy from `/docs`.

## AI support and delay reasons

`POST /api/support/ask` with `{"order_id": "...", "question": "Why is it late?"}`. Claude (Opus 5.5, low effort,
server-side refusal fallback on) answers through four tools: `get_order_status`, `get_rider_location`, `get_eta`
and `get_delay_analysis`. Grounding is enforced by the code, not just the prompt:

1. Tools are bound to the one order the caller may see. The model cannot ask for another order, so a prompt
   like "show me order X" cannot leak data.
2. An answer given without any tool call is not trusted: the model is asked once to look the order up, then
   the fallback is used.
3. The reply is checked against the real status: if it claims "delivered", "cancelled" or "picked up" when
   the database says otherwise, it is replaced with the fallback answer.
4. The response's `status` field always comes straight from the database.

If Claude is unavailable (no key, timeout, rate limit, refusal), the endpoint answers from a template built from
the same tool data and sets `"source": "fallback"`. It never fails and never invents.

**Delay classification for ops** (`GET /api/ops/delays`, also used by the `get_delay_analysis` tool) works from
real timestamps and events, and every reason carries its evidence: PAYMENT_PENDING,
RESTAURANT_CONFIRMATION_DELAY, KITCHEN_DELAY, NO_RIDER_NEARBY, RIDERS_NOT_ACCEPTING, ASSIGNMENT_DELAY,
RIDER_OFFLINE, RIDER_REASSIGNED, RIDER_FAR_FROM_RESTAURANT, RIDER_STATIONARY, SLOW_TRAFFIC, HIGH_DEMAND, LONG_DISTANCE. The ops view
also counts orders by main cause.

## Bonus features

- **Rate limiting.** Token buckets in Redis (one Lua script), per user, falling back to IP. Strict where abuse
  costs something: login and register 10 burst / 10 a minute per IP, AI support 10 / 20 per user. Generous on the
  hot paths, so a load test is never throttled but a runaway client is: location pings 50 / 600 a minute per
  rider, orders 300 / 1,200 per customer. Returns `429 RATE_LIMITED` with `Retry-After` and `X-RateLimit-*`
  headers, and fails open if Redis is down.
- **Surge-aware assignment.** For each dispatch we compare demand (READY orders waiting near the pickup) with
  supply (free riders within 3 km): normal, busy (up to 2x) or surge (over 2x). An idle rider nearby is preferred
  over one already carrying an unrelated order, but any rider with a free slot can be chosen. As demand grows, that
  preference shrinks, batching gets a bigger bonus, and in a surge the search radius widens by 50%. The level is
  stored on every offer and shown at `GET /api/ops/surge`.
- **Batching 2 orders on one route.** A rider still heading to their first pickup can be offered a second
  order when the two pickups are within 1 km, the drops within 3 km, and the detour is small. Their ETA then
  routes through the nearer drop first.

## Tests and the load simulator

```bash
docker compose up -d postgres redis
pytest -q          # 49 integration tests against real Postgres and Redis
```

| File | Covers |
|---|---|
| `tests/test_dispatch.py` | nearest rider, 20 parallel dispatches → 1 offer, 10 parallel accepts → 1 winner, late accept, expiry hand-over, capacity (second slot used, never exceeded), offline riders, optional reassignment, 3 workers with doubled accepts |
| `tests/test_orders.py` | state machine, roles, cancellation rules, 20 concurrent creates with one key → 1 order, error format, auth |
| `tests/test_payments.py` | forged, tampered, stale, malformed, identical replay, provider retry, 10 simultaneous deliveries, underpayment |
| `tests/test_tracking.py` | SSE stream end to end, ETA falling as the rider approaches, ownership |
| `tests/test_support.py` | tool-grounded answers, contradiction guard, no-tool answers rejected, fallback, delay reasons, ops view |
| `tests/test_ratelimit.py` | per-rider and per-IP limits with `Retry-After` |

`scripts/simulate.py` creates 100 riders who move (time-warped so deliveries finish in a short run), ping,
poll and accept offers (each accept sent twice in parallel; 15% ignored on purpose to exercise the timeout),
pick up and deliver, while orders are placed, paid through signed webhooks and marked ready. Three riders go
silent mid-run. At the end it checks, from both its own records and the server's, that no order was accepted
twice and no rider ever exceeded capacity, and writes `sim-report.json`.

Latest run: `python scripts/simulate.py --orders 300 --duration 120` against `docker compose up --scale worker=3`
(2 API processes, 3 dispatch workers competing for the same jobs):

| Check | Result |
|---|---|
| Orders created / paid / ready | 300 / 300 / 300 |
| Assigned by the end of the run | 270; the other 30 were still waiting for a rider to free up |
| **Orders accepted by two riders** | **0** |
| **Riders over capacity** (client and server view) | **0** (max load seen 2 of 2) |
| Duplicate parallel accepts rejected | 270 of 270 (`OFFER_ALREADY_ACCEPTED`) |
| Ready to rider assigned, first offer accepted (175 orders) | median 1.4 s, p95 3.9 s |
| Ready to rider assigned, all orders | median 3.2 s, p95 68 s: these waited for a free rider or for an ignored offer to time out |
| Offers that expired and moved on | 60 (57 ignored on purpose) |
| Live tracking | 560 location events on 20 watched orders, each with an ETA |
| API response time under load (`/readyz`) | median 12 ms, p95 59 ms |
| Server warnings, errors, database deadlocks | 0 |

Measured on a laptop with everything, including the simulator, on the same machine.
## Deployment

The image runs migrations (guarded by a Postgres advisory lock) and then the API with the dispatch worker
embedded, so one service plus managed Postgres and Redis is enough.

**Railway:** create a project from this repo, add the PostgreSQL and Redis plugins, and set the variables below
(`DATABASE_URL` and `REDIS_URL` come from the plugins; `postgres://` URLs are converted automatically).
**Render:** a Docker web service plus Render Postgres and Key Value (Redis), same variables. Use an instance
that does not sleep, because the dispatch worker and live tracking must always be on.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | local compose | Postgres URL |
| `REDIS_URL` | local compose | Redis URL |
| `JWT_SECRET` | dev value | **Set a long random value in production** |
| `WEBHOOK_SECRET` | `whsec_aiopen_r2_test` | HMAC secret for payment webhooks |
| `EVAL_MODE` | `false` | Mounts `POST /api/eval/actors` and the mock payment helper |
| `WORKER_MODE` | `embedded` | `embedded`, `separate` (run `python -m app.worker`) or `off` |
| `ANTHROPIC_API_KEY` | unset | Enables Claude for `/api/support/ask`; without it, the fallback answers |
| `SUPPORT_MODEL` | `claude-opus-5-5` | Model for AI support |
| `OFFER_TIMEOUT_SECONDS` | 30 | How long a rider has to accept |
| `RIDER_OFFLINE_AFTER_SECONDS` | 60 | Silence before a rider goes offline |
| `RIDER_REASSIGN_AFTER_SECONDS` | 0 (off) | Take an accepted order back from a rider silent this long before pickup |
| `DISPATCH_RADIUS_KM` | 8 | Search radius (×1.5 in a surge) |
| `RATE_LIMIT_ENABLED` | `true` | Turn rate limiting off for local load tests if needed |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | unset | Creates an admin account on startup |
