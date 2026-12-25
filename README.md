# Tomato: food-delivery dispatch backend

Orders, payments, rider locations, dispatch, live tracking and AI support for a city doing 50,000 orders a day.
When food is ready, the nearest free rider gets a 30-second offer; if they don't take it, the next rider does.
No order ever goes to two riders, no rider ever carries more than they can, and the customer watches the
rider move with an ETA that updates on every ping.

**It is live: [tomato-f9a0c7.indiasouthcentral.cloudapp.azure.com](https://tomato-f9a0c7.indiasouthcentral.cloudapp.azure.com)** · [API docs](https://tomato-f9a0c7.indiasouthcentral.cloudapp.azure.com/docs) ·
[live map](https://tomato-f9a0c7.indiasouthcentral.cloudapp.azure.com/live) · [a rush evening](https://tomato-f9a0c7.indiasouthcentral.cloudapp.azure.com/evening) · [test logins](#test-logins), no sign-up needed

![The start page: one order from payment to delivery, with a forged payment, 20 accepts at once and a question to support](docs/images/start-page.png)

## Look at it in two minutes

Open **[the live server](https://tomato-f9a0c7.indiasouthcentral.cloudapp.azure.com)**. (On your own computer: `docker compose up --build`, then
http://localhost:8000.)

1. **Watch** one order from the payment to the door, two orders on one trip, or more orders than riders. Your browser plays
   the customers, the restaurant and the riders with real requests, and the server says why it asked this rider and not another.
2. **Ask support anything,** in English, Hindi or Hinglish, and type as sloppily as you like. The page shows what the question was taken for.
3. **Check every point of the brief** with one button: 25 checks in 40 seconds, in the order of the brief's own table, each with
   the requests and the answers. Among them: twenty dispatchers at once, a late accept after a real wait of 30 seconds, forged and
   replayed payments, and a server and a worker that die at the worst moment.
4. **See a rush evening twice,** at `/evening`: under our first dispatch rule, and under the one that a test city found.

![The same rush evening at 21:02: under the old rule 78 meals are waiting for a rider, under the new one 26](docs/images/evening.png)

The same checks from a terminal, against any server:

```bash
node --experimental-eventsource scripts/checks.mjs https://tomato-f9a0c7.indiasouthcentral.cloudapp.azure.com
```

Then there are the API docs (`/docs`, `/redoc`), a public live map (`/live`, test mode only) and the admin's map (`/ops`).

## What is worth a closer look

| | |
|---|---|
| **[Which order gets the next free rider?](docs/MEASUREMENTS.md#which-order-should-the-next-free-rider-get)** | Our first rule sounded fair and sent riders across the whole city in a rush. No load test could show it. A test city that decides with the code of the real server did, and it found a better rule: **29% less waiting in a rush,** also for the slowest 5% and at the edge of town |
| **[Every order of events](#every-order-of-events)** | A rider accepts in the very moment the 30 seconds end. Which statement comes first? The tests let the real code run through **10,582 different orders of events** on a real database. No rule was broken in any |
| **[Bugs on purpose](#bugs-on-purpose)** | Are the tests any good? We put 701 small bugs into the code, one at a time: `<` instead of `<=`, a line left out. At first the tests noticed two out of three. Now it is **89%**, and one of the new tests found a real bug |
| **[Why this rider?](#why-this-rider)** | Every choice explains itself: `GET /api/orders/{id}/dispatch` says who was asked, who stood nearer, and why not them |
| **[An ETA that learns](#live-tracking-and-eta)** | From the last deliveries around the restaurant. In a rush it is wrong by half as much |
| **[Support in English, Hindi and Hinglish](#ai-support-and-delay-reasons)** | A language model (Gemini or Groq) looks the order up through tools, and code checks every fact and number in its answer. Without one there is a plain answer from the same data |
| **[A small model of our own](#our-own-small-model)** | "bruh its been forever": what does that customer want? Word rules understood 16 of 60 questions like this. With a small model that we trained ourselves it is **58 of 60**. It only says what a question is about, so it cannot invent an answer |

**Stack:** Python 3.12, FastAPI, PostgreSQL 16 (SQLAlchemy 2 async, Alembic), Redis 7 (GEO, Streams, pub/sub), Gemini and Groq for AI support.
One deployable with clear modules; the dispatch worker is a process of its own.

**Guides:** [architecture](ARCHITECTURE.md) with the data model and the trade-offs, [how dispatch works](docs/DISPATCH.md) for
whoever changes it, [measurements](docs/MEASUREMENTS.md), [runbook](docs/RUNBOOK.md) for whoever runs it.

## Contents

- [Quick start](#quick-start) and [test logins](#test-logins)
- [Feature status](#feature-status)
- [Architecture](#architecture)
- [API](#api) and the [order state machine](#order-state-machine)
- [Dispatch](#dispatch): [no double assignment](#how-double-assignment-is-prevented), [late accepts](#what-happens-when-a-rider-accepts-after-the-timeout), [lost jobs](#what-happens-when-a-job-gets-lost), [location writes](#how-location-writes-scale)
- [Live tracking and ETA](#live-tracking-and-eta)
- [Payments](#payments)
- [AI support and delay reasons](#ai-support-and-delay-reasons)
- [Security, and what happens when something breaks](#security-and-what-happens-when-something-breaks)
- [Bonus features](#bonus-features)
- [Tests](#tests) and the [load simulator](#the-load-simulator)
- [Deployment](#deployment) and [running it](#running-it-backups-alerts-updates)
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
python scripts/lab.py                                     # a whole evening in a test city, under seven dispatch rules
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
| Admin who may only look, on the live server | `judge@tomato.test` / `look-but-do-not-touch`, for `/ops` and everything under `/api/ops`: delay reasons, dispatch times, the counters of the safety rules. It sees every order there, so please test with made-up addresses |
| Admin | On your own computer `admin@tomato.local` / `admin-password-change-me`. The live server's is not public, because an admin can cancel anybody's order |

```bash
curl -X POST https://tomato-f9a0c7.indiasouthcentral.cloudapp.azure.com/api/eval/actors -H "Content-Type: application/json" \
  -d '{"riders": 3, "restaurants": 1, "customers": 1, "near": {"lat": 12.9716, "lng": 77.5946}, "rider_capacity": 2}'
```

Test riders are online where the hook put them for 60 s, and longer with every location they send.

## Feature status

| The brief asks for | Status | Checked by (in `tests/`, unless it says otherwise) |
|---|---|---|
| **M1** Four roles with JWT, validation, one error format | done | `test_security`, `test_sessions`, `test_viewer`, `test_contract`, `test_hostile` |
| **M2** Order states, cancellation rules, idempotent creation | done | `test_orders`, `test_chaos`, `test_every_order` |
| **M3** Rider positions in Redis GEO, offline after 60 s | done | `test_dispatch`, `test_hardening`, and [2,000 pings a second](#how-location-writes-scale) |
| **M4** Nearest free rider first, 30 s to accept, safe in parallel | done | `test_dispatch`, `test_queue`, `test_every_order`, and the [load runs](#the-load-simulator) |
| **M5** Live tracking with an ETA that updates | done, with SSE | `test_tracking`, `test_usual`, and the load runs, which follow 20 orders live |
| **M6** Signed payment webhook, each event once, no cooking before the payment | done | `test_payments` |
| **M7** Support answers from real order data through tool calls, delay reasons for ops | done. The language models need a free key (`GEMINI_API_KEY`, `GROQ_API_KEY`); without one, plain answers from the same data | `test_support`, `test_support_matrix`, `test_support_hindi`, `test_reader`, `test_declined`, `test_ops` |
| **G1** Tests for dispatch races | done | [`test_every_order`](#every-order-of-events), `test_dispatch`, `test_queue`, `test_chaos` |
| **G2** Simulator with 200 orders and 100 moving riders | done, usually with 300 orders | `scripts/simulate.py`; `test_simulator` checks that it notices what is wrong |
| **Bonus** Two orders on one route, surge, rate limits | done | the start page, `scripts/demo_bonus.py`, `test_route`, `test_dispatch`, `test_ratelimit` |
| **Not asked for** | [backups, alerts, updates without a break](#running-it-backups-alerts-updates), logins that renew themselves, menus, part payments and refunds we owe, a live map, a reason for every choice of a rider, accidents at the press of a button | `test_watch`, `test_sessions`, `test_explain`, `test_faults`, `deploy/drill.sh` |

**Not done:** nobody sends refunds (we record and list exactly what is owed), the ETA knows no traffic jams, and one server is
a single point of failure. The tests give the language models' part prepared answers; it has not run with a real key yet.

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
| `POST /api/orders` | customer | Place an order. The `Idempotency-Key` header is required (`400` without it); a repeat within seven days returns the same order (`Idempotent-Replayed: true`) |
| `GET /api/orders/{id}` | parties of the order | Order with `id`, `status`, `total`, live ETA, and the rider's position while they work on it |
| `GET /api/orders` | anyone logged in | My orders, newest first (admins: everybody's). Filters: `status`, `refund_due=true`, `restaurant_id`, `customer_id`. Pages: `limit` and `offset`; `next_offset` is the next one |
| `POST /api/orders/{id}/status` | per transition | Body `{"status": "READY"}`. Only legal moves, by the right role |
| `GET /api/orders/{id}/track` | parties of the order | **SSE** live stream (see below) |
| `GET /api/orders/{id}/events` | parties of the order | Full timeline: status changes, offers, payments. Only admins see which riders were asked, from how far, and what an offer was batched with |
| `GET /api/orders/{id}/dispatch` | admin; in test mode the parties of a test order too | [Why this rider?](#why-this-rider) Every step of the search, in words and in numbers |
| `POST /api/riders/{id}/location` | that rider | Ping `{"lat", "lng"}` (optional `speed_kmh`, `heading`) |
| `GET /api/riders/{id}/offers` | that rider | `{"offers": [{"offer_id", "order_id", "expires_at", ...}]}` |
| `POST /api/riders/{id}/offers/{offerId}/accept` | that rider | Accept within 30 s |
| `POST /api/riders/{id}/offers/{offerId}/decline` | that rider | Decline within 30 s; the order moves on at once. Later, the offer has expired: `409 OFFER_EXPIRED`, as for an accept |
| `GET /api/riders/{id}/stream` | that rider | SSE feed of new offers |
| `POST /api/payments/webhook` | payment provider | Signed `payment.succeeded` / `payment.failed` events |
| `POST /api/support/ask` | customer, restaurant, admin | `{"order_id", "question"}`, in English, Hindi or Hinglish |
| `GET /api/riders/{id}` | that rider | Load, position, and the planned stops in order (`route`) |
| `GET`, `PUT /api/restaurants/{id}/menu` | anyone logged in; that restaurant | Read or publish a menu |
| `GET /api/ops/overview`, `/delays`, `/riders`, `/orders`, `/surge`, `/dispatch` | admin | Live numbers, delay reasons, map data, surge; how long each stage of dispatch takes, how many searches it needed, what is waiting |
| `GET /api/live/map` | anyone (test mode only) | What `/live` shows: test riders and orders, no ids or names |
| `POST /api/ops/orders/{id}/take-back` | admin | Take an accepted order back from a rider who cannot collect it. Say from whom (`rider_id`) or send an `Idempotency-Key`: a repeat that arrives late must not take it from the next rider |
| `POST /api/auth/register`, `/login`, `GET /api/auth/me` | anyone | Accounts and tokens |
| `POST /api/auth/refresh`, `/logout` | whoever has the refresh token | Renew a login without the password; end it on this device |
| `GET /api/ops/health` | admin | What is wrong right now, if anything: the watchdog's checks |
| `GET /metrics` | admin, or `METRICS_TOKEN` | Prometheus format: requests by route and status, how long they take, dispatch, riders |
| `GET /health` | anyone | Are the database and Redis there? (`/healthz` and `/readyz` are for the container host) |
| `POST /api/eval/actors` | test hook | Create riders, restaurants and customers with tokens; [each run is a small world of its own](#dispatch) |
| `POST /api/eval/break/{server, worker, dispatchers, phone}/{id}` | test hook | An accident at the press of a button, for test orders and test riders only: the server dies right after READY was saved, a worker dies with the order in its hands, twenty dispatchers look for the same order, a phone goes silent |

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
| READY → CANCELLED | the system | no rider took it for two hours: nobody wants that food any more, and the money goes back |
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
6. **Test runs are small worlds of their own** (`app/dispatch/fleets.py`). Riders and restaurants made in one call of the
   test hook only find each other, so a test never inherits riders or unfinished orders from the one before it, or from
   somebody trying things out in the same place. Somebody made on their own later (one more rider) joins in.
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
considered for the same rider, and **every 5 minutes it has waited count as 1 km closer**. A new order next door cannot
keep jumping the queue, and no rider is sent across the city past food that is going cold beside them. It was 10 seconds
once, which sounds fairer and made everybody wait longer: 37 minutes instead of 26 in a rush.
[How we found out](docs/MEASUREMENTS.md#which-order-should-the-next-free-rider-get).

**The route planner** (`app/dispatch/route.py`) decides the order of a rider's stops: the order accepted
first leads, and another stop goes first only if it adds at most 1 km. Dispatch, ETAs, live tracking and the rider app
all use this one plan, so they cannot disagree.

### Why this rider?

`GET /api/orders/{id}/dispatch` tells the search for a rider step by step, from what was written down in the same transaction
as each offer:

> Asked rider B, 1.4 km: the nearest one who can take it. Rider A is nearer (right there), but has other stops first and would
> bring it later.

> Nobody within 8 km has room for another order. We keep looking, and whoever gets a free place is asked at once.

Riders are letters, so nobody has to compare ids, and every text comes with its numbers. Ops use it to answer a rider who asks
"why not me?", and the start page shows it on the map.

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
  expiry sweeper. And `tests/test_every_order.py` does not hope for collisions, it [tries them all](#every-order-of-events).

Capacity works the same way: the accept runs
`UPDATE riders SET active_orders = active_orders + 1 WHERE id = ? AND active_orders < capacity`, and a CHECK
constraint (`active_orders <= capacity`) makes Postgres reject anything above capacity even if the code were
wrong. Offers themselves are only made when `active_orders + open offers < capacity`, under the rider's row lock.

Proved by `tests/test_dispatch.py` (20 parallel dispatches of one order make one offer; 10 parallel accepts of
one offer have one winner; three workers with every accept sent twice), by `tests/test_every_order.py` and by the simulator below.

### What happens when a rider accepts after the timeout

The accept's `UPDATE offers SET status = 'ACCEPTED' WHERE ... AND status = 'PENDING' AND expires_at > clock_timestamp()`
changes 0 rows, so nothing is assigned and the rider gets `409 OFFER_EXPIRED`. The deadline is checked against
the database clock inside the transaction, so it holds even if the expiry sweeper has not run yet; in that
case the accept itself marks the offer expired and re-queues the order. If the sweeper got there first, the
order is already on its way to the next rider. Either way the order is never assigned to the late rider, and
an accept racing the sweeper is serialized by the offer's row lock.

### What happens when a job gets lost

The queue is only the quick way to a worker. What says that an order needs a rider is its row in Postgres: READY, no rider, no open
offer. It is saved in the same transaction as the status change, so it can never be missing. Every second, one worker looks for orders
that need a rider and that nobody is going to look at, and puts them back on the queue. So an order whose job never arrived (Redis was away,
or the API died right after saving READY) gets its rider after 3 to 4 seconds, and one whose worker died with it after about 10.
[All cases](docs/DISPATCH.md#what-happens-when-a-job-gets-lost), and two of them on the start page, where you can make them happen.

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

One ping costs 1.9 ms of processor time in all, so one core takes the pings of about 2,500 riders
([what each request costs](docs/MEASUREMENTS.md#what-one-request-costs)).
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

**When a connection breaks,** a browser's `EventSource` opens it again after 3 s. Nothing is replayed, because nothing has to be: the
first event of every connection is the whole state of the order. The last event of a finished order has the id `end`, and a browser that
comes back with it gets a `204`, the only answer that makes it stay away. A rider's feed works the same way, and looks for offers whose
message was lost when it has been quiet for 15 s. One person can have five streams of the same order open; one more closes the oldest,
never the newest, because a phone that lost its network leaves dead streams behind that look alive.

**ETA model.** Travel time is straight-line distance × 1.3 (road factor) ÷ speed, where speed is the rider's own
recent average from their pings (smoothed, clamped to 8–45 km/h) or 20 km/h when unknown. While cooking: kitchen time
left + finding a rider + the ride. **How long finding a rider takes is learned:** the middle one of the last 30 deliveries around
the restaurant, from the last 45 minutes, and 2 minutes as long as there are fewer than five. In a rush that halves the error of the
ETA before a rider has the order, from 29 to 14 minutes ([measured](docs/MEASUREMENTS.md#an-eta-that-learns)). Once a rider is assigned: their planned stops up to this customer's door, with
90 s for each stop on the way. So if the rider has another delivery first, this customer's ETA says so. Reading the
order and watching the stream use the same calculation.

**Fan-out.** Each API process keeps one Redis pattern subscription and passes messages to the in-memory queues
of its SSE connections, so thousands of open streams cost one Redis connection per process.

## Payments

`POST /api/payments/webhook` with `X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`.

| Case | Result |
|---|---|
| Valid, new event | 200; order PAID (accepted at once for auto-accept restaurants) |
| Wrong signature, or body changed after signing | `401 INVALID_SIGNATURE` (constant-time comparison) |
| Timestamp more than 5 minutes off | `401 STALE_WEBHOOK`: a captured old request cannot be replayed |
| The very same request again within the 5 minutes: same event, same signature | `409 WEBHOOK_REPLAYED` with `"duplicate": true` in its `details`: that is a recording. Nothing changes |
| The same event sent again and signed anew, as a provider does when it is not sure that we got it | 200 with `"duplicate": true`; nothing changes |
| Missing or malformed header | `401 MALFORMED_SIGNATURE` |
| Amount missing, negative, not a number, absurdly large, or with more than two decimals (99.999 is not 100) | `400 INVALID_PAYLOAD`: we never assume how much was paid |
| Amount below the order total | order marked UNDERPAID, not accepted; a second payment for the rest completes it |
| The same event id for a different payment (other order, amount or type) | `409 EVENT_ID_REUSED`: calling it a duplicate would lose that payment without a word |
| Paid twice, or more than the total | order stays PAID and goes on; the extra shows as its `refund_due` |
| Payment for a cancelled order | order marked REFUND_DUE, `refund_due` is everything they paid |

**When our answer got lost,** a sender does not know whether we have the payment. Whatever they do then, it counts once:

| They send | They get | Which means |
|---|---|---|
| the event again, signed anew | 200, `"duplicate": true`, and what came of it | we had it already |
| the very same bytes, because their HTTP library repeats requests by itself | `409 WEBHOOK_REPLAYED`, also with `"duplicate": true` | we had it already, so they can stop. To hear what came of it: sign it anew |
| the very same bytes, and the first attempt had broken off before it was saved (a `500`, a dead server) | 200, `"duplicate": false` | nothing was left of the first attempt, so this one counts |
| the very same bytes, more than 5 minutes later | `401 STALE_WEBHOOK` | sign it anew |

The event id is inserted (`ON CONFLICT DO NOTHING`) in the same transaction that updates the order, so an event
takes effect exactly once even when copies arrive at the same moment. A provider's repeat gets a 200 rather than an error,
because an error would make it repeat forever; it signs each attempt with the time of that attempt, and that is how we tell it from a copy. A restaurant cannot accept an unpaid order
(`409 PAYMENT_REQUIRED`). Every payment is added to the order's `amount_paid`; what we owe back is counted at
`GET /api/ops/overview` and listed by `GET /api/orders?refund_due=true`. `POST /api/payments/mock/pay` (test mode) signs a real event and sends it through
the same path, handy from `/docs`.

## AI support and delay reasons

`POST /api/support/ask` with `{"order_id": "...", "question": "Why is it late?"}`. A language model answers through a tool that can look up five
things: `get_order_status`, `get_rider_location`, `get_eta`, `get_delay_analysis` and `get_dispatch_history` (how many riders were asked, did not
answer or declined). Two providers with a free plan can do that, Gemini and Groq. An answer takes three requests: one model chooses what to look
up, the same one writes the answer, and the other provider checks it. Whoever has reached the limit of its plan, or does not answer, is
left alone for a while, and the other one takes over. An answer reaches the customer only if it survives every check:

1. The tool is bound to the one order the caller may see. The model cannot name another order, so a question
   like "show me order X" cannot leak data.
2. An answer given without looking the order up is not used.
3. The model has to state its facts in fixed fields (status, rider assigned, ETA, late or not, delay reasons), and code
   compares each one with the database.
4. Every number in the reply must appear in the tool data.
5. A second model, of the other provider if there is a key for it, compares the wording with the same data. Code can compare numbers, but not notice
   that "it just left the kitchen" is untrue. `scripts/eval_support.py` measures how well it does on labelled sentences.

Free plans may use what they are sent to improve their products. So they get the question and the facts about the order, but no names, ids or
coordinates of the people.

If no provider's answer survives (no key, a limit, a timeout, a failed check), the customer gets
a plain answer built from the same data, with `"source": "fallback"`. That one fits the question too, and answers every
part of it: "can I cancel and get my money back?" is told whether they still can, and how much comes back. "I never
received it!" gets an apology and what our records show, not a cheerful "delivered". The words of the question only choose
which facts are told, so "it was delivered, right?" gets "No, not yet" for as long as that is true.

**Ask in Hindi, and the answer is in Hindi:** "मेरा ऑर्डर कहाँ है?" or "mera order kahan hai?". The model answers in whatever language the
question has. The plain answers have every sentence once in English, Hindi and Hinglish, side by side in one file
(`app/support/words.py`), and the tests ask each question in all three, in every state of an order, and demand the same facts. The
answer's `language` says how the question was understood.

The `status` field always comes from the database, and `evidence` holds what every tool returned, so anybody can check
the answer against it.

### Our own small model

Who understands the customer when no language model can answer? At first only word rules did. They know "cancel my order", but not
"ditch my order", and nobody can write a rule for everything. So a small language model of our own reads the question now. It
understands "ditch", "the chicken was rancid" and "i want my dough back", although none of these words is in its practice questions.

- **What it is:** two readers whose chances are multiplied, so a topic has to convince both. One knows what words mean: an open model
  with 23 million numbers (all-MiniLM-L6-v2, Apache License 2.0), which we taught our 19 topics. The other knows how words are spelled:
  it learned from nothing but our practice questions which groups of letters are typical for a topic, and so "nahi", "nhi" and "nahin"
  are nearly the same to it.
- **How it learned:** from about 2,750 practice questions, nearly half of them in Hindi and Hinglish. That takes ten minutes on a laptop without a
  graphics card ([`training/`](training/README.md)). Hindi letters become Latin ones first: "मेरा ऑर्डर कहाँ है" is read as "mera order kahan hai".
- **What it does:** it says what a question is about, and how sure it is. Below 50% the word rules decide.
- **"Do not cancel it. Where is my order?"** only asks where it is. Anybody who looks for what a question is about also finds the
  cancelling in it, the model as well as the word rules. So [one file of rules](app/support/declined.py) comes first and takes out what
  somebody turns down, in English, Hindi and Hinglish. Everything else with a "not" in it stays a question: "why was it not cancelled",
  "cancel nahi ho raha". Of 40 sentences written after the rules, it read 39 correctly at first sight. All 335 are in
  [`training/declined.txt`](training/declined.txt), and the answer's `understood.declined` says what was turned down.
- **What it cannot do:** write. The answer is put together from the database, as always. It can misunderstand a question, but it
  cannot invent a status.
- **How it runs:** inside the API, about 10 ms a question on one processor. Reading means multiplying tables of numbers, and that is
  written out in one short file ([`app/support/reader.py`](app/support/reader.py)), so the server needs no AI library.

| Questions that it never practised, and how many were understood | Word rules alone | With our model |
|---|---|---|
| 50 typical ones, put together by me | 36 at first, 48 with new rules | **50** (41 at first) |
| 60 casual ones, like "bruh its been forever" | 16 | **58** |
| 60 casual ones in Hinglish and Hindi, like "yaar had hai do ghante lag gaye" | 21 | **57** |
| 3,603 from a public dataset, by other people and for shops in general | 68% | **80%** |

The last row is the honest one: nobody here wrote those questions, and nothing was changed because of them. (Claude helped to write the
practice questions and wrote the casual ones, so real customers will do worse there.) Every plain answer says
who read the question: `"understood": {"topics": ["cancel"], "by": "our model", "sure": 0.93}`. More about it, and what else we tried:
[docs/MEASUREMENTS.md](docs/MEASUREMENTS.md#what-does-the-customer-mean).

### Delay reasons for ops

**Delay classification** (`GET /api/ops/delays`, also used by the `get_delay_analysis` tool) works from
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
- **An admin who may only look** (`VIEWER_EMAIL`, `VIEWER_PASSWORD`) gets `403 READ_ONLY` for everything else. That is decided in the one place
  every endpoint with a login goes through, so none can forget it, and `test_viewer` tries them all. Without the settings nobody can log in.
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
  `GET /api/ops/surge`, for the whole city and for each test run: those are worlds of their own, and dispatch goes by theirs.
- **Batching 2 orders on one route.** Two orders share a bag when the route planner collects the second on the way and
  it still arrives at most 3 km later than it would alone. The rider app gets the combined stops from
  `GET /api/riders/{id}`: collect, collect, deliver, deliver.

See all three on the start page, or in 15 seconds from a terminal, on any server in test mode: `python scripts/demo_bonus.py --base-url https://...`

- **Batching:** a second order on the same route goes to the rider who has the first; one the other way does not.
- **Surge:** a rider 10 km away is out of range for one order, and is asked once three are waiting.
- **Rate limiting:** of 80 questions to support at once, 60 are answered and the rest get a `429`; another customer is answered as usual.

## Tests

```bash
docker compose up -d postgres redis
pytest -q          # 996 tests, nearly all against a real Postgres and a real Redis
```

| What | Where | Among other things |
|---|---|---|
| **Matching** | `test_dispatch`, `test_queue`, `test_route`, `test_fleets`, `test_explain` | a free rider behind 70 full ones, 20 dispatchers for one order, 24 for 8 riders without a deadlock, three workers with every accept sent twice, workers that die or stand still, lost jobs, a hundred riders coming online at once |
| **Every order of events** | `test_every_order`, `test_schedules` | see below |
| **Money and orders** | `test_orders`, `test_payments` | one key sent 20 times at once, forged, changed, old and recorded webhooks, ten copies of one payment at the same moment, part payments, refunds, prices from the menu, what nobody pays for or can deliver |
| **Tracking and ETA** | `test_tracking`, `test_eta`, `test_usual`, `test_privacy` | every message arrives or is made up for, the ETA in every state against numbers worked out on paper, who may see what and until when |
| **Support** | `test_support`, `test_support_matrix`, `test_support_hindi`, `test_reader`, `test_declined`, `test_delays` | each check on the AI's answers, and what happens when a provider fails, every order state against every kind of question, the same facts in three languages, our own model against the original library and against questions from outside, every delay reason from both sides of its limit |
| **Everybody at once** | `test_chaos` | 300 random actions by everybody, some at the same moment, with every bookkeeping rule checked after each step (`CHAOS_SEED` repeats a run). Then the same while messages to Redis get lost or come too late, and old requests come a second time: a repeat changes nothing, and in the end Redis and the database agree |
| **Enemies and accidents** | `test_security`, `test_sessions`, `test_viewer`, `test_hostile`, `test_hardening`, `test_ratelimit`, `test_resilience`, `test_faults` | absurd input, somebody else's things on every endpoint, limits that made-up addresses cannot escape, working without Redis, connections that break in the middle of a statement |
| **The contract** | `test_brief`, `test_contract`, `test_geo` | the brief's own examples, field by field; every answer of every endpoint against what `/docs` promises; places in whatever shape they are sent |
| **Running it** | `test_watch`, `test_ops` | one alert when something breaks and one when it is over; the pages, and that they run nothing a user typed |
| **Our own tools** | `test_simulator`, `test_lab`, `test_bugs` | the simulator fails a bad run; the test city decides as the real server does; the bugs made on purpose are the ones that were promised |

CI runs all of it on every push, then the quick start above word for word with the 25 checks of the start page against it, and
`deploy/drill.sh`, a fire drill for the server setup.

### Every order of events

Most bugs of a system like this hide in the moment when two things happen at once. A test that fires twenty requests hopes to
hit it. `tests/test_every_order.py` does not hope: a gate stands before every statement and every commit of two or three
real transactions, on a real Postgres, and the test opens the gates in every order there is (`tests/schedules.py`). After each
one it checks the rules, and that everybody was told the truth.

Nineteen situations, among them: a rider accepts while their 30 seconds end, or while the order is cancelled; two workers look for a
rider for the same order; two orders want the last free place of the same rider; ops take an order back while the rider collects it; a
payment arrives twice, or while the customer cancels; one order is sent twice; an order is given up in the very moment somebody is found
for it. The short ones run in every order there is, the long ones in every order that interrupts somebody at most two or three times.

**10,582 orders of events, and no rule was broken in any** ([report](reports/every-order.json)). A smaller part of them runs on every push;
`EVERY_ORDER=all` tries them all in half an hour.

Would it notice a mistake? We built nine into the code, one at a time: a lock left out, a rider's load not checked again under the lock, an
accept that does not look at the deadline, and so on. It noticed all nine, and printed the order of steps that leads there.

Waiting is no deadlock. Who waits for a lock that another one of them holds is stuck until that one goes on, and if all are stuck, it is a
deadlock. But somebody from outside can hold a lock for a moment as well: Postgres itself does when it cleans a table up. The test took
any wait for one of ours. So it could fail for no good reason, and a reviewer saw it fail once. Now it looks at who holds the lock
(`tests/test_schedules.py`): with an outsider who locked a table for 20 ms again and again, all four situations we tried failed before,
and none does now.

Its limit: it cannot stop Postgres in the middle of a single statement. For those moments there are the constraints in the
database, and the tests with many requests at once.

### Bugs on purpose

A test that also passes with a bug in the code says nothing. `scripts/bugs.py` makes small bugs, one at a time: `<` becomes `<=`, `and`
becomes `or`, a condition is always true, a statement is left out, a number is one more. There are 3,974 of them in this code. We put in
701, picked at random, and ran the tests that touch the line. A bug counts as noticed when the same test fails twice in a row.

- **At first the tests noticed about two out of three.** They ran many lines without looking at what those did. One said "at most 30 paid
  answers", and would have been happy with none.
- **Now they notice 89%.** On the way the suite grew from 617 to 884 tests: a rider who signs up can really work, the pretend payment is
  closed on a real server, every loop of the dispatch worker goes on after an error.
- **One of the new tests found a real bug.** A server that started said that it was listening for live messages as soon as it had asked Redis
  for them, and not when Redis had said yes.

Most of the others make no difference that anybody would have to notice: a pause of 16 seconds instead of 15, `>` instead of `>=` between two
moments, one more digit behind the point.

### The load simulator

`python scripts/simulate.py --orders 300 --riders 100 --duration 120 --strict` plays the graders' evening: 100 riders move, ping,
poll and answer (each accept sent twice at once, 15% of the offers ignored on purpose, three riders go silent), while 300 orders are
placed, paid through signed webhooks and made ready. It fails if an order was accepted twice, if a rider ever had too much, if **an
order waited although a free rider was in range** (checked every second), if a customer saw something wrong at the end, or if the run
proves nothing. `--strict` also wants 95% of the first offers within half a second and 99% within one, over all orders.

**On the live server** (2 processors in Hyderabad, the simulator on a laptop about 90 ms away, 24 December) all 300 orders got a rider, none
got two, and no rider had too much. The first offer came after 38 / 72 / 133 / 189 ms (median / 95% / 99% / slowest), nothing failed, and all 20
live connections held ([report](reports/live-server.json)). 299 meals arrived: one was with a rider who had gone silent on purpose.
Without such riders all 300 arrived ([report](reports/live-server-all-delivered.json)). Half of the processor time was still free. These two
ran without an admin's login, so whether an order waited although a rider was free was only checked in the runs below.

Three ways, on a laptop (i5-13500H) on 24 December, **all passed:**

| | Everything on 2 CPUs (`deploy/`) | API + 3 dispatch workers | Riders on the live feed |
|---|---|---|---|
| Orders placed and paid within 120 s / given to a rider | 300 / 300 | 300 / 300 | 300 / 299 (a rider was still deciding about the last one) |
| **Orders accepted by two riders** | **0** | **0** | **0** |
| **Riders with more than they can carry** | **0** | **0** | **0** |
| **Orders that waited although a free rider was in range** | **0** | **0** | **0** |
| Food ready to first offer: median / 95% / 99% / slowest | 62 / 132 / 196 / 248 ms | 63 / 125 / 174 / 318 ms | 63 / 105 / 186 / 235 ms |
| Errors / live connections that broke off | 0 / 0 | 0 / 0 | 0 / 0 |


### Measured, too

| | |
|---|---|
| **Seven of these load runs in a row** on the same server, 2,100 orders | no error. The median first offer came after 55 ms in the first run and in the last, and the app's memory stays at 299 MB |
| **A month of history** (1.5 million orders, 11.5 million events) | the first offer after 59 ms (median), as with an empty database |
| **A rush:** 600 orders and 400 riders in two minutes, while a backup is made | 0 errors, first offers after 0.22 s (median), 0.7 s (99%) |
| **One of two servers and one of three workers killed** halfway | all 300 orders assigned, nothing happened twice, live connections back within a second |
| **Six times that rush,** more than the server can take | every order is placed; a fair line for database connections made the difference (before: up to 13% of the orders lost) |
| **The version before and this one, side by side** | what made first offers late, and what did not get better |

All of it, with how it was done: [docs/MEASUREMENTS.md](docs/MEASUREMENTS.md).

## Deployment

**One small server, everything on it** (`deploy/`): any Ubuntu machine with 2 CPUs and 4 GB, for example a free one from a
cloud's trial or student credit. (`deploy/azure.sh`, run in the Azure Cloud Shell, creates one from an Azure for Students
credit, opens its ports and gives it a web address. It takes the nearest region this account may use, and no size that would eat up
the credit too soon. The live server was made this way: 2 processors and 8 GB in Hyderabad. `deploy/aws.sh`, in the AWS CloudShell,
creates one from the credit of a new AWS account.) Anywhere else, allow ports 80 and 443 in the cloud's firewall. Unless it is on Azure, point a free
[DuckDNS](https://www.duckdns.org) name at the server. Then, on the server:

```bash
curl -fsSL https://raw.githubusercontent.com/Prathamcodin/tomato-dispatch/main/deploy/setup.sh -o setup.sh
sudo bash setup.sh
```

It installs Docker, asks for the address, an admin email, (optionally) the free AI keys and whether to send alerts to your
phone, creates every other secret on the server, and starts Caddy (which gets and renews the HTTPS certificate), the app,
Postgres and Redis. Only ports 80 and 443 are open; all of it restarts by itself after a crash or a reboot. Run it again to
update to the newest version; the settings are kept.

The image runs migrations (one instance at a time, and again if they meet a query of the version still running), then the
API and the dispatch worker, each in its own process. (Inside the API's process, matching would wait in line behind every
request: a busy API would mean late offers.)

**Railway or Render** work too: one Docker service from this repo plus their Postgres and Redis, and the variables
`JWT_SECRET`, `ADMIN_EMAIL`, `ADMIN_PASSWORD`, `EVAL_MODE=true` for the graders and `GEMINI_API_KEY`, `GROQ_API_KEY` (`DATABASE_URL`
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
| **24 Dec** | The test city, every order of events, the ETA that learns, a reason for every choice of a rider, answers in Hindi and Hinglish, the stories and checks on the start page, bugs on purpose, our own small model and its practice questions | The waiting rule, there since the first day, made everybody wait longer in a rush (**the test city**). The tests ran many lines without noticing what they did: of the first 144 small bugs put in on purpose, 46 went unnoticed (**bugs on purpose**). A server said that it was listening for live messages before Redis had confirmed it (**a test written because of those bugs**). What a request costs was measured three times too high, because a health check in the same container was counted too (**looking into the container**). The word rules for support looked thorough and understood 14 of 40 casual questions, and four things that customers ask for had no answer at all (**questions from outside**). "Do not cancel it" was taken for a wish to cancel (**a review**) |
| **25 Dec** | Tests in which messages get lost and requests come a second time, much later. Support through Gemini and Groq, where one writes the answer and the other checks it | An order could be taken from the wrong rider: "take it back" meant whoever has it, so a repeat that came late hit the next one. Finished orders stayed on a rider's list if one message got lost (**a review**). My first test for this passed with both bugs put back in, so it was made harder until it failed. A new filter broke the public live map (**the test suite**). The AI that checks support answers turned down true ones, like "if you cancel, the 240 you paid is due back to you" (**real questions on the live server**), and let "I will cancel it for you now" through (**labelled sentences**): nobody had told it our rules. The first correction still got 2 of 72 sentences wrong, so it stayed off the server until all 72 were right |

**What no AI decides in this system:** who gets an order, what was paid, what status an order has, and when the food will come.
That is ordinary code. The language model only puts into words what the database says, and only answers that pass
[five checks](#ai-support-and-delay-reasons) reach a customer. Our own model only says what a question is about.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | local compose | Postgres URL |
| `REDIS_URL` | local compose | Redis URL |
| `ENVIRONMENT` | `production` | `development` allows the example secrets (docker compose sets it) |
| `JWT_SECRET` | none | **Required in production**: at least 32 random characters |
| `WEBHOOK_SECRET` | `whsec_aiopen_r2_test` | HMAC secret for payment webhooks. **Must be private (32+ characters) in production unless `EVAL_MODE=true`** |
| `EVAL_MODE` | `false` | Test mode: `POST /api/eval/actors` and `/api/eval/break/...`, the mock payment helper, the public live map, and the start page's stories and checks |
| `WORKER_MODE` | the image: its own process; otherwise `embedded` | `embedded` (inside the API), `separate` (run `python -m app.worker`) or `off` |
| `GEMINI_API_KEY`, `GROQ_API_KEY` | unset | Free keys for `/api/support/ask`. One is enough, with both each checks the other. On the server: `sudo tomato ai-keys` |
| `GEMINI_MODEL`, `GROQ_MODEL` | `gemini-3.5-flash-lite`, `openai/gpt-oss-120b` | Which models |
| `SUPPORT_AI_PER_ADDRESS_PER_MINUTE`, `SUPPORT_AI_PER_MINUTE` | 30, 600 | Paid AI answers per address and for everybody; above that the plain answer is given |
| `JWT_TTL_SECONDS`, `REFRESH_TTL_DAYS` | 43200 (12 h), 30 | How long an access token and a refresh token last |
| `ALERT_URL`, `HEARTBEAT_URL`, `METRICS_TOKEN` | unset | Where problems are sent; what is called while all is well; who may read `/metrics` besides admins |
| `BACKUP_UPLOAD_URL`, `BACKUP_EVERY_MINUTES`, `BACKUP_MB_PER_SECOND` | unset, 60, 2 | Where backups are copied to; how often and how fast they are made (`deploy/`) |
| `OFFER_TIMEOUT_SECONDS` | 30 | How long a rider has to accept |
| `RIDER_REOFFER_COOLDOWN_SECONDS` | 60 | How long a rider who let an order go is not asked about it again |
| `RIDER_OFFLINE_AFTER_SECONDS` | 60 | Silence before a rider goes offline |
| `UNPAID_ORDER_TIMEOUT_MINUTES` | 30 | When an order that is not paid for is cancelled |
| `TEST_ORDER_TIMEOUT_HOURS` | 3 | When an order of a test run that nobody touches any more is closed. Real orders never are |
| `NO_RIDER_TIMEOUT_MINUTES` | 120 | When an order that no rider takes is cancelled, and its money due back |
| `MAX_DELIVERY_KM` | 15 | How far from the restaurant we deliver, in a straight line |
| `DISPATCH_RADIUS_KM` | 8 | Search radius (×1.5 in a surge) |
| `RATE_LIMIT_ENABLED` | `true` | Turn rate limiting off for local load tests if needed |
| `CLIENT_IP_HEADER` | detected on Railway and Render | The header with the caller's address that your proxy always overwrites |
| `WEB_CONCURRENCY` | one per CPU, at most 4 | API processes in the image, about 170 MB each (80 of them for our own model) |
| `VIEWER_EMAIL`, `VIEWER_PASSWORD` | unset | An admin who may look at everything and change nothing, for judges or a screen on the wall. Everything but looking gets `403 READ_ONLY` |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | unset | The admin account, created or updated on startup. A new password ends its logins, a new address locks the account before |
