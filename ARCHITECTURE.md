# Architecture

How Tomato is built, where its data lives, and what we gave up for what. The [README](README.md) describes the API,
[docs/DISPATCH.md](docs/DISPATCH.md) the matching of orders and riders in detail,
[docs/MEASUREMENTS.md](docs/MEASUREMENTS.md) what was measured, and [docs/RUNBOOK.md](docs/RUNBOOK.md) what to do when something
is wrong.

**The one idea: Postgres knows what is true, Redis only makes it quick.** Everything in Redis can be lost, doubled or out of
date without an order going to two riders. It is rebuilt from Postgres, or from the riders' next pings.

## Diagram

```mermaid
flowchart TB
    apps["Customer app, restaurant app, rider app"]
    pay[Payment provider]
    ai[Gemini, Groq]
    api["<b>API</b><br/>orders, payments, riders, tracking, support, ops"]
    worker["<b>Dispatch worker</b><br/>finds a rider for every order that is ready"]
    pg[("<b>PostgreSQL</b><br/>what is true: orders,<br/>offers, payments")]
    redis[("<b>Redis</b><br/>what is quick: positions,<br/>jobs, live events")]

    apps <-->|"requests, a ping every 5 s,<br/>live events back (SSE)"| api
    pay -->|"signed webhook"| api
    ai <-->|"support questions,<br/>answers to check"| api
    api -->|"transactions,<br/>row locks"| pg
    api <-->|"positions, jobs,<br/>live events"| redis
    redis <-->|"jobs, riders nearby,<br/>live events"| worker
    worker -->|"lock order and rider,<br/>save the offer"| pg
```

The API and the worker are the same image, started as separate processes. Both can run as often as needed: neither keeps
anything in memory that another one would miss.

| Module | What it owns |
|---|---|
| `app/orders` | Order API, state machine with role rules, idempotent creation, pricing, timeline |
| `app/restaurants` | Menus. Once a restaurant has one, prices come from it and nowhere else |
| `app/payments` | Webhook signature check, replay protection, idempotent processing, mock provider |
| `app/riders` | Location pings (Redis GEO, one Lua script per ping), offers, accept and decline |
| `app/dispatch` | Queue and its side lanes (Redis), matching engine, route planner, scoring (surge, batching, fairness), worker loops, stopwatch, who may serve whom in a test run (`fleets`), and why a rider was asked (`explain`) |
| `app/tracking` | Live connections (SSE: one Redis subscription per process serves them all), tracking state cache, ETA model, and what deliveries around here usually take (`usual`) |
| `app/support` | AI support: the language models (`providers`), what they are asked (`agent`), the checks on its answers (`grounding`), delay reasons (`delays`). The plain answers: what is asked (`understand`: our own small model in `reader`, and word rules in `topics`), what is said (`fallback`), in which words and which language (`words`) |
| `app/ops` | The public live map's data, and the admin's views: overview with safety invariants, delays, riders, surge; taking an order back |
| `app/eval` | The graders' test hook, and accidents on purpose (`faults`). Mounted only when `EVAL_MODE=true` |
| `training` | Not on the server: the practice and test questions of our own model, and the scripts that train and measure it |
| `app/pages` | The pages: start page with its stories and checks, the rush evening, the live map. Plain HTML and JavaScript modules, no build step; `main.py` serves these files and no others |

## The path of one order

```mermaid
sequenceDiagram
    autonumber
    participant C as Customer
    participant K as Restaurant
    participant A as API
    participant P as Postgres
    participant R as Redis
    participant W as Worker
    participant D as Rider
    C->>A: POST /api/orders with an Idempotency-Key
    A->>P: order and key, in one transaction
    Note over A,P: signed payment webhook: PAID, then ACCEPTED
    K->>A: status READY
    A->>P: READY. This row is the record that a rider is needed
    A->>R: a job with the order's id. Only a hint, it may get lost
    R->>W: the job
    W->>R: who is online near the restaurant?
    W->>P: lock the order, lock the best rider, save the offer
    W-->>D: offer, 30 seconds
    D->>A: accept
    A->>P: offer ACCEPTED, rider's load up by one, order gets the rider: all or nothing
    loop every 5 seconds
        D->>A: location
        A->>R: one script, no Postgres
        A-->>C: position and ETA (SSE)
    end
    D->>A: PICKED_UP, DELIVERED
```

Matching never happens inside a request: the restaurant's READY is answered as soon as it is saved.

## Data model

```mermaid
erDiagram
    users ||--o| customers : "is a"
    users ||--o| restaurants : "is a"
    users ||--o| riders : "is a"
    users ||--o{ refresh_tokens : "logs in with"
    customers ||--o{ orders : places
    restaurants ||--o{ orders : cooks
    riders |o--o{ orders : "carries (rider_id)"
    orders ||--o{ offers : "is offered in"
    riders ||--o{ offers : receives
    orders ||--o{ order_events : "has a history of"
    orders |o--o{ payment_events : "is paid by"
    orders ||--o{ idempotency_keys : "was made with"

    users {
        uuid id PK
        text role "customer, restaurant, rider or admin"
        text email UK "none for test users"
        text password_hash "Argon2"
    }
    restaurants {
        uuid id PK
        float lat
        float lng
        jsonb menu "prices come from here"
        bool auto_accept
        text fleet
    }
    riders {
        uuid id PK
        int capacity "1 to 10"
        int active_orders "CHECK 0 to capacity"
        text fleet
    }
    orders {
        uuid id PK
        uuid rider_id FK "one column, so one rider"
        text status
        text payment_status
        numeric total
        numeric amount_paid "all payments together"
        int version "goes up with every change"
        int usual_extra_seconds "for the ETA: what others took"
        timestamptz ready_at "and one for every step"
    }
    offers {
        uuid id PK
        uuid order_id FK "UNIQUE while PENDING, UNIQUE when ACCEPTED"
        uuid rider_id FK
        text status
        timestamptz expires_at "the 30 seconds"
        text close_reason
    }
    order_events {
        bigint id PK
        text type "status, offer, payment"
        jsonb data
    }
    payment_events {
        text id PK "the provider's event id"
        numeric amount
        text outcome
    }
    idempotency_keys {
        uuid user_id PK
        text key PK
        text request_hash
        uuid order_id FK
    }
    refresh_tokens {
        text token_hash PK
        uuid family "one login"
        timestamptz used_at
    }
```

**The rules are part of the tables,** so not even wrong code gets past them:

| This must never happen | What makes it impossible |
|---|---|
| An order with two riders | `orders.rider_id` is one column, and an accept only fills it `WHERE rider_id IS NULL` |
| Two riders asked about one order at the same time, or two who accepted it | Two partial unique indexes on `offers (order_id)`: one `WHERE status = 'PENDING'`, one `WHERE status = 'ACCEPTED'` |
| A rider with more than they can carry | `CHECK (active_orders >= 0 AND active_orders <= capacity)` |
| The same payment counted twice | The provider's event id is the primary key of `payment_events`, saved in the transaction that changes the order |
| The same order placed twice | `(user_id, key)` is the primary key of `idempotency_keys`, saved in the transaction that creates the order |

**In Redis,** all of it replaceable:

| What | How it is kept | If it is lost |
|---|---|---|
| Where online riders are, and when they last pinged | a GEO set, a sorted set, a hash per rider | back with their next ping |
| The dispatch queue, and orders to look at again later | a Stream with a consumer group, sorted sets | rebuilt from the orders in Postgres within seconds |
| An order's state for tracking | a small JSON per order | read from Postgres again |
| What the last deliveries in a neighbourhood took | a short list per neighbourhood | the ETA assumes two minutes again until five new ones are in |
| Messages to open streams | pub/sub | a stream that was quiet for 15 s compares versions and sends the whole state |
| Rate limits, counters | hashes | start again at zero |

## Trade-offs

| We chose | We could have taken | Why | What it costs us |
|---|---|---|---|
| **Postgres decides who gets an order** (row locks, unique indexes, CHECKs) | Locks in Redis | A Redis lock ends when its time is up, also when its owner is only slow. Then two workers hold it. A row lock ends with its transaction | Every offer and every accept is a database transaction |
| **A small queue of our own** on Redis Streams | Celery, RabbitMQ | A job here does not mean "run this function" but "this order needs a rider", and that has to survive the loss of the job | More code of our own: eight loops, explained in [docs/DISPATCH.md](docs/DISPATCH.md) |
| **Positions only in Redis** | Postgres with PostGIS | 10,000 riders are 2,000 writes a second, and only the newest position matters | No record of where a rider has been |
| **One offer at a time,** for 30 s | Ask several riders, the first one wins | The brief wants it, and no rider accepts in vain | A rider who does not answer costs up to 30 s |
| **An open offer takes one of the rider's places** | Count only what they have accepted | Nobody is ever offered more than they can carry | A silent rider blocks one place until the offer ends |
| **Waiting counts little:** 5 minutes are worth 1 km when orders compete for a rider | The oldest order always first, or a fixed queue | The oldest first sends riders across the city, and in the end everybody waits longer ([measured](docs/MEASUREMENTS.md#which-order-should-the-next-free-rider-get)) | An order at the edge of town can see a few newer ones go first. It gets its rider sooner all the same |
| **Match each order at once** | Collect orders and riders for a minute, and match all of them together | The brief wants a rider within seconds, and in our test city it gains only 1 to 6% | Those 1 to 6% |
| **SSE** for tracking | WebSocket | The customer only listens. It is ordinary HTTP, and browsers reconnect by themselves | One direction. Riders answer with ordinary requests |
| **The whole state first** on every connection | Store events and replay the missed ones | Nothing to store, and nothing can be missing after a break | What happened during a break is seen as a result, not step by step (the timeline endpoint has the steps) |
| **Straight line × 1.3** and the rider's measured speed for the ETA | Routes from a map service | Nothing else to pay for or to wait for, and every ping corrects the estimate | It knows no rivers, one-way streets or traffic jams |
| **One deployable** with modules | A service for each part | An order, its offer and its rider change in one transaction. Between services that would be a distributed one | Everything is released together. (The API and the worker are separate processes already) |
| **The AI explains, code decides:** each answer is checked against the database, or replaced | Let the model answer freely | A customer must never read a status that is not true | A second small model call for every answer, and sometimes a plainer sentence |
| **Our own small model reads, and never writes:** it picks a topic, code answers from the database | Let a small model write the answers too | A small model that writes makes things up. One that only picks from 19 topics cannot | 80 MB in every API process, and a question it misunderstands gets a true answer to something else |
| **Limits, tracking and caches may fail,** orders and payments go on | Stop everything when Redis is away | People can still order and pay | No new riders are found and nobody is seen moving until it is back |
| **A provider's repeat gets a 200, a copy a `409`.** A repeat is signed anew, a copy carries the old signature | The same answer for both | A provider repeats an event until it gets a 200; somebody who recorded a request must not hear that it worked | We keep the signature of every payment event |
| **An order nobody can deliver ends after two hours** | Search for ever | The food is no longer worth bringing, the customer gets their money back, and the search costs nothing any more | Ops have to be quicker than that if they want to save it |

## How far it goes, and what comes next

50,000 orders a day are 0.6 a second on average. The load tests run at 2.5 a second (300 orders in 2 minutes) on two
processors that also carry Postgres, Redis and everything else; the README has the results, also for a rush and for a
database with a month of orders in it.

1. **A second server.** One machine is the weakest point today: while it is down, so is everything. The app needs no change
   for a managed Postgres with a standby and a second app server.
2. **More riders.** API processes come first (they keep nothing, so add more), then Redis: split the set of riders by city or
   zone, since nobody is ever matched across cities.
3. **Better ETAs.** One function turns a distance into a time (`app/tracking/eta.py`), so a map service would go in there.
4. **Real refunds.** We record exactly what is owed and list it for the admin, but nobody sends the money back yet.
