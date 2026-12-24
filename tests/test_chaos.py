"""Chaos: thousands of random actions by customers, restaurants, riders, admins, the payment provider and the background
jobs, some of them at the same moment, and after every step the books must still be straight.

What "straight" means is in check(). A failure prints the seed; CHAOS_SEED=<seed> repeats exactly that run.
"""

import asyncio
import os
import random
import time
import uuid

import pytest
from sqlalchemy import text

from app.core import keys
from app.core.after import run_after_commit
from app.core.db import session_factory
from app.core.redis import get_redis
from app.dispatch.engine import dispatch_order
from app.dispatch.queue import planned
from app.dispatch.worker import expire_offers, presence_once, reconcile_once, retry_once, run_job, serve_riders_once
from app.orders import service as orders_service
from app.payments import service as payments_service
from app.riders import offers as riders_offers
from app.tracking.state import load_order_state
from tests.helpers import actors, an_admin, auth, keyed, send_webhook, set_status, sql, webhook_body

STEPS = int(os.environ.get("CHAOS_STEPS", "300"))


async def rows(statement: str, **params: object) -> list:
    async with session_factory()() as s:
        return list((await s.execute(text(statement), params)).all())


async def check(where: str, *, redis_too: bool = True) -> None:
    """Everything that must hold between any two actions."""
    problems = []

    def expect(found: list, what: str) -> None:
        if found:
            problems.append(f"{what}: {found[:3]}")

    expect(await rows("SELECT order_id FROM offers WHERE status = 'ACCEPTED' GROUP BY order_id HAVING count(*) > 1"),
           "an order accepted by two riders")  # fmt: skip
    expect(await rows("""SELECT r.id, r.active_orders, count(o.id) FROM riders r
                         LEFT JOIN orders o ON o.rider_id = r.id AND o.status IN ('READY', 'PICKED_UP')
                         GROUP BY r.id HAVING r.active_orders <> count(o.id)"""), "a rider's load differs from their orders")
    expect(await rows("SELECT id FROM riders WHERE active_orders > capacity"), "a rider over capacity")
    expect(await rows("""SELECT f.id, o.status, o.rider_id FROM offers f JOIN orders o ON o.id = f.order_id
                         WHERE f.status = 'PENDING' AND (o.status <> 'READY' OR o.rider_id IS NOT NULL)"""),
           "an open offer for an order that is not waiting")  # fmt: skip
    expect(await rows("""SELECT o.id FROM orders o WHERE o.status IN ('READY', 'PICKED_UP') AND o.rider_id IS NOT NULL AND
                         (SELECT count(*) FROM offers f WHERE f.order_id = o.id AND f.status = 'ACCEPTED' AND f.rider_id = o.rider_id) <> 1"""),
           "a rider who has an order without having accepted it")  # fmt: skip
    expect(await rows("SELECT id FROM orders WHERE status = 'PICKED_UP' AND rider_id IS NULL"), "food on the road without a rider")
    expect(await rows("""SELECT id, status, payment_status FROM orders
                         WHERE status IN ('ACCEPTED', 'READY', 'PICKED_UP', 'DELIVERED') AND payment_status <> 'PAID'"""),
           "an order going ahead without being paid")  # fmt: skip
    expect(await rows("SELECT id FROM orders WHERE payment_status = 'PAID' AND amount_paid < total"), "PAID without the money")
    expect(await rows("""SELECT id, payment_status, amount_paid FROM orders WHERE status = 'CANCELLED' AND amount_paid > 0
                         AND payment_status <> 'REFUND_DUE'"""), "a cancelled order whose money is not marked for refund")
    expect(await rows("""SELECT id FROM orders WHERE (status = 'DELIVERED' AND (picked_up_at IS NULL OR delivered_at < picked_up_at))
                         OR (picked_up_at IS NOT NULL AND picked_up_at < ready_at) OR (ready_at IS NOT NULL AND ready_at < accepted_at)"""),
           "steps in the wrong order")  # fmt: skip

    if redis_too:
        problems += await redis_disagrees()
    assert not problems, f"after {where}:\n" + "\n".join(problems)


async def redis_disagrees() -> list[str]:
    problems, redis = [], get_redis()
    carried: dict[str, set[str]] = {}
    for rider_id, order_id in await rows("SELECT rider_id, id FROM orders WHERE status IN ('READY', 'PICKED_UP') AND rider_id IS NOT NULL"):
        carried.setdefault(str(rider_id), set()).add(str(order_id))
    for (rider_id,) in await rows("SELECT id FROM riders"):
        cached = await redis.smembers(keys.rider_orders(rider_id))
        if set(cached) != carried.get(str(rider_id), set()):
            problems.append(f"Redis thinks rider {str(rider_id)[:8]} carries {sorted(cached)}, the database {sorted(carried.get(str(rider_id), set()))}")
    for order_id, version, status in await rows("SELECT id, version, status FROM orders"):
        state = await load_order_state(redis, order_id)
        if state and (state["v"] != version or state["status"] != status):
            problems.append(f"Redis has order {str(order_id)[:8]} as {state['status']} v{state['v']}, the database {status} v{version}")
    return problems


class World:
    def __init__(self, client, rng: random.Random, a: dict) -> None:
        self.c, self.rng, self.a = client, rng, a
        self.admin = an_admin()
        self.orders: list[dict] = []  # with their customer and restaurant
        self.log: list[str] = []
        self.pinged: dict[str, float] = {}  # when each rider last sent their position
        self.silent_until: dict[str, float] = {}  # riders whose phone is off for a while

    async def phones(self) -> None:
        """Like a real rider app: a position every few seconds, unless the phone is off."""
        now = time.time()
        for rider in self.a["riders"]:
            if now - self.pinged.get(rider["id"], 0) > 10 and now > self.silent_until.get(rider["id"], 0):
                await self.ping(rider)

    def pick(self, items: list):
        return self.rng.choice(items) if items else None

    async def orders_where(self, condition: str) -> list[str]:
        return [str(r[0]) for r in await rows(f"SELECT id FROM orders WHERE {condition}")]

    def order(self, order_id: str) -> dict:
        return next(o for o in self.orders if o["id"] == order_id)

    def rider(self, rider_id: object) -> dict:
        return next(r for r in self.a["riders"] if r["id"] == str(rider_id))

    # ---------- actions ----------

    async def place(self) -> None:
        cust, rest = self.pick(self.a["customers"]), self.pick(self.a["restaurants"])
        body = {"restaurant_id": rest["id"], "items": [{"name": "Thali", "price": self.rng.choice([90, 150]), "quantity": 1}]}
        r = await self.c.post("/api/orders", json=body, headers=keyed(cust))
        assert r.status_code == 201, r.text
        self.orders.append({**r.json(), "customer": cust, "restaurant": rest})

    async def pay(self) -> None:
        order_id = self.pick(await self.orders_where("payment_status <> 'PAID' OR status = 'CANCELLED'"))
        if order_id:
            order = self.order(order_id)
            amount = self.rng.choice([order["total"], order["total"], order["total"] / 2, order["total"] * 2])
            kind = self.rng.choice(["payment.succeeded"] * 5 + ["payment.failed"])
            r = await send_webhook(self.c, webhook_body(order_id, amount, kind=kind))
            assert r.status_code == 200, r.text

    async def ready(self) -> None:
        order_id = self.pick(await self.orders_where("status = 'ACCEPTED'"))
        if order_id:
            r = await set_status(self.c, {"id": order_id}, self.order(order_id)["restaurant"], "READY")
            assert r.status_code == 200 or r.json()["error"]["details"]["from"] == "CANCELLED", r.text  # at the very same moment

    async def cancel(self) -> None:
        order_id = self.pick(await self.orders_where("status NOT IN ('DELIVERED', 'CANCELLED')"))
        if order_id:
            order = self.order(order_id)
            who = self.rng.choice([order["customer"], order["restaurant"], self.admin])
            r = await set_status(self.c, {"id": order_id}, who, "CANCELLED")
            assert r.status_code in (200, 403, 409), r.text

    async def dispatch(self) -> None:
        order_id = self.pick(await self.orders_where("status = 'READY' AND rider_id IS NULL"))
        if order_id:
            await dispatch_order(uuid.UUID(order_id))

    async def answer_offer(self) -> None:
        offers = await rows("SELECT id, rider_id FROM offers WHERE status = 'PENDING'")
        if not offers:
            return
        offer_id, rider_id = self.pick(offers)
        rider = self.rider(rider_id)
        if self.rng.random() < 0.15:  # too late
            await sql("UPDATE offers SET expires_at = now() - interval '1 second' WHERE id = :id", id=offer_id)
        verb = self.rng.choice(["accept"] * 4 + ["decline"])
        r = await self.c.post(f"/api/riders/{rider['id']}/offers/{offer_id}/{verb}", headers=auth(rider))
        assert r.status_code in (200, 409), r.text

    async def expire(self) -> None:
        offers = await rows("SELECT id FROM offers WHERE status = 'PENDING'")
        if offers and self.rng.random() < 0.7:  # the 30 s run out for one of them
            await sql("UPDATE offers SET expires_at = now() - interval '1 second' WHERE id = :id", id=self.pick(offers)[0])
        await expire_offers("expires_at <= clock_timestamp()", "timeout")

    async def crowd(self) -> None:
        """An offer answered several times at once: by its rider (twice), by another rider, and declined."""
        offers = await rows("SELECT id, rider_id FROM offers WHERE status = 'PENDING'")
        if not offers:
            return
        offer_id, rider_id = self.pick(offers)
        rider, other = self.rider(rider_id), self.pick(self.a["riders"])
        tries = [(rider, "accept"), (rider, "accept"), (other, "accept"), (rider, "decline")]
        answers = await asyncio.gather(
            *(self.c.post(f"/api/riders/{who['id']}/offers/{offer_id}/{verb}", headers=auth(who)) for who, verb in tries)
        )
        assert sum(r.status_code == 200 for r in answers) <= 1 and all(r.status_code < 500 for r in answers), [r.text for r in answers]

    async def pick_up(self) -> None:
        found = await rows("SELECT id, rider_id FROM orders WHERE status = 'READY' AND rider_id IS NOT NULL")
        if found:
            order_id, rider_id = self.pick(found)
            who = self.pick([self.rider(rider_id)] * 3 + [self.order(str(order_id))["restaurant"], self.admin])
            r = await set_status(self.c, {"id": str(order_id)}, who, "PICKED_UP")
            assert r.status_code in (200, 403, 409), r.text  # 403/409: taken back or cancelled a moment ago

    async def deliver(self) -> None:
        found = await rows("SELECT id, rider_id FROM orders WHERE status = 'PICKED_UP'")
        if found:
            order_id, rider_id = self.pick(found)
            r = await set_status(self.c, {"id": str(order_id)}, self.rider(rider_id), "DELIVERED")
            assert r.status_code in (200, 403, 409), r.text  # 403/409: taken back or cancelled a moment ago

    async def take_back(self) -> None:
        order_id = self.pick(await self.orders_where("status = 'READY' AND rider_id IS NOT NULL"))
        if order_id:
            rider_id = (await rows("SELECT rider_id FROM orders WHERE id = :id", id=uuid.UUID(order_id)))[0][0]
            named, key = {"rider_id": str(rider_id)} if rider_id else {}, {"Idempotency-Key": uuid.uuid4().hex}
            by_key = self.rng.random() < 0.5 or not named
            r = await self.c.post(f"/api/ops/orders/{order_id}/take-back", json={} if by_key else named, headers=auth(self.admin) | (key if by_key else {}))
            assert r.status_code in (200, 409), r.text

    async def ping(self, rider: dict | None = None) -> None:
        rider = rider or self.pick(self.a["riders"])
        if time.time() < self.silent_until.get(rider["id"], 0):
            return
        self.pinged[rider["id"]] = time.time()
        rest = self.pick(self.a["restaurants"])
        here = {"lat": rest["lat"] + self.rng.uniform(-0.02, 0.02), "lng": rest["lng"] + self.rng.uniform(-0.02, 0.02)}
        r = await self.c.post(f"/api/riders/{rider['id']}/location", json=here, headers=auth(rider))
        assert r.status_code == 200, r.text

    async def go_silent(self) -> None:
        rider = self.pick(self.a["riders"])
        self.silent_until[rider["id"]] = time.time() + self.rng.uniform(3, 15)
        await get_redis().zadd(keys.RIDERS_SEEN, {rider["id"]: time.time() - 120})
        await presence_once()

    async def jobs(self) -> None:
        """What the worker would do: every queued job, the riders who became free, and the retries that are due."""
        redis = get_redis()
        await retry_once()
        await serve_riders_once()
        for _, job in await redis.xrange(keys.DISPATCH_STREAM):
            await run_job(job)
        await redis.delete(keys.DISPATCH_STREAM, keys.DISPATCH_QUEUED)

    async def forget(self) -> None:
        """What is cached about finished orders runs out, and Redis loses one of the others."""
        for order_id in [*await self.orders_where("status IN ('DELIVERED', 'CANCELLED')"), self.pick(await self.orders_where("true"))]:
            await get_redis().delete(keys.order_track(order_id))

    async def unpaid(self) -> None:
        order_id = self.pick(await self.orders_where("status = 'PLACED' AND payment_status <> 'PAID'"))
        if order_id:
            await sql("UPDATE orders SET updated_at = now() - interval '31 minutes' WHERE id = :id", id=uuid.UUID(order_id))
            await reconcile_once()


ACTIONS = {
    "place": 2, "pay": 4, "ready": 4, "cancel": 1, "dispatch": 4, "answer_offer": 5, "crowd": 1, "expire": 1, "pick_up": 3,
    "deliver": 3, "take_back": 0.7, "ping": 1.5, "go_silent": 0.3, "jobs": 2, "unpaid": 0.2,
}  # fmt: skip


@pytest.mark.parametrize("run", range(int(os.environ.get("CHAOS_RUNS", "1"))))
async def test_the_books_stay_straight_whatever_happens(client, run):
    seed = int(os.environ.get("CHAOS_SEED", random.randrange(10**9)))
    rng = random.Random(seed)
    a = await actors(client, riders=6, restaurants=2, customers=5, capacity=2)
    world = World(client, rng, a)
    for rider in a["riders"]:
        await world.ping()
        await client.post(f"/api/riders/{rider['id']}/location", json={"lat": a["restaurants"][0]["lat"], "lng": a["restaurants"][0]["lng"]},
                          headers=auth(rider))  # fmt: skip
    names, weights = list(ACTIONS), list(ACTIONS.values())
    for step in range(3 * STEPS):
        if step >= STEPS and step % 25 == 0:  # until enough has happened to prove something: chance decides how fast
            done = dict(await rows("SELECT status, count(*) FROM orders GROUP BY status"))
            if done.get("DELIVERED", 0) >= 3 and done.get("CANCELLED", 0) >= 3:
                break
        chosen = rng.choices(names, weights, k=rng.choice([1, 1, 1, 2, 3]))  # sometimes at the same moment
        world.log.append(f"{step}: {' + '.join(chosen)}")
        await world.phones()
        try:
            await asyncio.gather(*(getattr(world, name)() for name in chosen))
            await check(f"step {step} ({' + '.join(chosen)})")
        except AssertionError as exc:
            raise AssertionError(f"CHAOS_SEED={seed}\n" + "\n".join(world.log[-8:]) + f"\n{exc}") from None
    reached = dict(await rows("SELECT status, count(*) FROM orders GROUP BY status"))
    offers = dict(await rows("SELECT coalesce(close_reason, status), count(*) FROM offers GROUP BY 1"))
    print(f"\nseed {seed}: orders {reached}, offers {offers}")
    assert reached.get("DELIVERED", 0) >= 3 and reached.get("CANCELLED", 0) >= 3, "the run did too little to prove anything"


# ---------- the same with messages that get lost and requests that come again


EVERYTHING = """
    SELECT 'order', id::text, status, coalesce(rider_id::text, ''), payment_status, amount_paid::text, version::text FROM orders
    UNION ALL SELECT 'offer', id::text, status, rider_id::text, coalesce(close_reason, ''), '', '' FROM offers
    UNION ALL SELECT 'rider', id::text, active_orders::text, '', '', '', '' FROM riders ORDER BY 1, 2
"""
# More of what goes wrong when it comes twice: riders lose orders, and others get them
ROUGH = {**ACTIONS, "take_back": 5, "dispatch": 6, "answer_offer": 9, "pick_up": 4, "deliver": 5, "cancel": 2, "forget": 6}
DOES_NOT_COUNT = ("/location", "/api/auth", "/api/eval")  # a second ping is a new ping


@pytest.mark.parametrize("run", range(int(os.environ.get("CHAOS_RUNS", "1"))))
async def test_lost_messages_and_late_repeats_do_no_lasting_harm(client, monkeypatch, run):
    """After every commit there is work left to do in Redis, and any of it can get lost or come too late. And any request can
    come a second time, much later: whatever has happened since, a repeat of something that was done must change nothing."""
    seed = int(os.environ.get("CHAOS_SEED", random.randrange(10**9)))
    rng, late = random.Random(seed), []

    async def unreliable(what: str, steps) -> None:
        for step in steps:
            fate = rng.random()
            if fate < 0.15:
                continue
            if fate < 0.3:
                late.append(step)
            else:
                await run_after_commit(what, [step])

    for module in (orders_service, riders_offers, payments_service):
        monkeypatch.setattr(module, "run_after_commit", unreliable)

    done: list[tuple] = []
    send = client.request

    async def remembered(method, url, **kwargs):
        response = await send(method, url, **kwargs)
        if method != "GET" and response.status_code < 300 and not any(part in str(url) for part in DOES_NOT_COUNT):
            done.append((method, url, kwargs))
        return response

    monkeypatch.setattr(client, "request", remembered)
    a = await actors(client, riders=6, restaurants=2, customers=5, capacity=2)
    world, names, weights, repeats = World(client, rng, a), list(ROUGH), list(ROUGH.values()), 0
    for rider in a["riders"]:
        await world.ping(rider)
    try:
        for step in range(STEPS):
            await world.phones()
            chosen = rng.choice(["repeat", "late", *rng.choices(names, weights, k=5)])
            world.log.append(f"{step}: {chosen}")
            if chosen == "late" and late:
                await run_after_commit("late", [late.pop(rng.randrange(len(late)))])
            elif chosen == "repeat" and done:
                method, url, kwargs = rng.choice([call for call in done if "take-back" in call[1]] or done if rng.random() < 0.5 else done)
                before = await rows(EVERYTHING)
                response = await send(method, url, **kwargs)
                after = await rows(EVERYTHING)
                assert before == after, f"a repeat of {method} {url} {kwargs.get('json')} got {response.status_code} and changed {sorted(set(before) ^ set(after))}"
                repeats += 1
            elif chosen in names:
                await getattr(world, chosen)()
            await check(f"step {step} ({chosen})", redis_too=False)
        assert repeats > 10
        # Now nothing gets lost any more: the workers do their rounds, the riders go on sending where they are, and all is well again
        for module in (orders_service, riders_offers, payments_service):
            monkeypatch.setattr(module, "run_after_commit", run_after_commit)
        await run_after_commit("late", late)
        for order_id in await world.orders_where("status IN ('DELIVERED', 'CANCELLED')"):  # hours later
            await get_redis().delete(keys.order_track(order_id))
        await sql("""UPDATE orders SET accepted_at = accepted_at - interval '1 hour', ready_at = ready_at - interval '10 seconds',
                     last_dispatch_at = last_dispatch_at - interval '1 hour' WHERE status = 'READY'""")
        for _ in range(2):
            await reconcile_once()
            world.pinged.clear()
            world.silent_until.clear()
            await world.phones()
        await check("everything has settled")
        waiting = [str(r[0]) for r in await rows("""SELECT id FROM orders o WHERE status = 'READY' AND rider_id IS NULL
                                                    AND NOT EXISTS (SELECT 1 FROM offers f WHERE f.order_id = o.id AND f.status = 'PENDING')""")]  # fmt: skip
        assert await planned(get_redis(), waiting) == set(waiting), "an order that nobody is going to look at"
    except AssertionError as exc:
        raise AssertionError(f"CHAOS_SEED={seed}\n" + "\n".join(world.log[-8:]) + f"\n{exc}") from None
