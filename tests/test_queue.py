"""The dispatch queue and its lanes: a new order is searched for once and at once, whatever else goes on, and no order is
lost, whatever breaks. Real workers, real Redis and Postgres."""

import asyncio
import contextlib
import time
import uuid
from collections.abc import AsyncIterator

import pytest
from redis.exceptions import TimeoutError as RedisTimeoutError
from sqlalchemy import func, select

from app.core import keys
from app.core.db import session_factory
from app.core.redis import get_redis
from app.dispatch import engine, queue
from app.dispatch.engine import dispatch_order
from app.dispatch.timing import COUNTED
from app.dispatch.worker import recover_once, retry_once, run_job, run_worker, serve_riders_once
from app.models import Offer, Order
from app.orders import service
from tests.helpers import (
    accept,
    actors,
    an_admin,
    auth,
    clear_queue,
    open_offers,
    ping,
    ready_order,
    set_status,
    sql,
)


@contextlib.asynccontextmanager
async def workers(count: int = 2) -> AsyncIterator[None]:
    stop = asyncio.Event()
    running = [asyncio.create_task(run_worker(stop)) for _ in range(count)]
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(*running)


async def seconds_until_offered(orders: list[dict], within: float) -> float:
    """Until every one of these orders has had an offer."""
    started, ids = time.perf_counter(), {uuid.UUID(o["id"]) for o in orders}
    while time.perf_counter() - started < within:
        async with session_factory()() as s:
            offered = set(await s.scalars(select(Offer.order_id).where(Offer.order_id.in_(ids))))
        if offered == ids:
            return time.perf_counter() - started
        await asyncio.sleep(0.02)
    raise AssertionError(f"{len(ids - offered)} of {len(ids)} orders got no offer within {within} s")


async def riders_served() -> None:
    """Until the workers have dealt with every rider who became free."""
    while await get_redis().zcard(keys.DISPATCH_RIDERS):  # noqa: ASYNC110 - another process would do this
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.05)


async def today(client) -> dict:
    return (await client.get("/api/ops/dispatch", headers=auth(an_admin()))).json()["today"]


async def searches_per_order() -> list[int]:
    async with session_factory()() as s:
        return sorted(await s.scalars(select(Order.dispatch_attempts)))


async def everybody_online(client, a: dict) -> None:
    await asyncio.gather(*(ping(client, rider, rider["lat"], rider["lng"]) for rider in a["riders"]))


async def orders_at_once(client, a: dict, count: int) -> list[dict]:
    customers, restaurants = a["customers"], a["restaurants"]
    return await asyncio.gather(*(ready_order(client, customers[i % len(customers)], restaurants[i % len(restaurants)]) for i in range(count)))


# ---------- new orders come first, and are searched for once


async def test_a_crowd_of_riders_coming_online_does_not_hold_up_new_orders(client):
    """Free riders were jobs on the same queue once, and searched for every order they saw, new ones too: 145 searches
    for these 10 orders."""
    a = await actors(client, riders=100, restaurants=3, customers=5)
    await everybody_online(client, a)
    orders = await orders_at_once(client, a, 10)
    assert await get_redis().xlen(keys.DISPATCH_STREAM) == 10  # the 100 riders are not in front of them
    async with workers(2):
        assert await seconds_until_offered(orders, within=5) < 2
        await riders_served()
    counts = await today(client)
    assert counts["searches"] == counts["offered"] == 10 and counts["riders_woken"] == 100, counts
    assert await searches_per_order() == [1] * 10


async def test_riders_who_become_free_leave_new_orders_to_their_own_job(client):
    a = await actors(client, riders=3)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    await everybody_online(client, a)
    assert await serve_riders_once() == 3
    assert (await today(client))["searches"] == 0
    ((_, job),) = await get_redis().xrange(keys.DISPATCH_STREAM)
    await run_job(job)
    assert [len(await open_offers(client, rider)) for rider in a["riders"]].count(1) == 1
    assert await searches_per_order() == [1] and job["order_id"] == order["id"]


async def test_a_crowd_serves_the_orders_that_were_left_waiting(client):
    """These did search, and found nobody: now they are what the riders are for. Two workers wake thirty riders at once,
    and still nobody is asked twice and no order is searched for over and over."""
    a = await actors(client, riders=30, restaurants=2, customers=3)
    orders = await orders_at_once(client, a, 6)
    for order in orders:
        assert (await dispatch_order(uuid.UUID(order["id"]))).outcome == "no_rider"
    await get_redis().flushdb()  # no job and no retry: only the riders can help
    await everybody_online(client, a)
    async with workers(2):
        assert await seconds_until_offered(orders, within=5) < 2
        await asyncio.sleep(1)  # whoever stepped back looks again
    async with session_factory()() as s:
        per_order = (await s.execute(select(Offer.order_id, func.count()).group_by(Offer.order_id))).all()
    assert [n for _, n in per_order] == [1] * 6
    assert (await today(client))["searches"] <= 3 * 6


async def test_a_rider_who_becomes_free_during_the_search_is_found_right_after(client, monkeypatch):
    """The search did not see the rider, and the rider did not see the order, which was not left waiting yet. Without a
    second look the order would wait for its first retry, with a free rider next door."""
    a = await actors(client, riders=1)
    rider, rest = a["riders"][0], a["restaurants"][0]
    order = await ready_order(client, a["customers"][0], rest)
    look_around = engine.nearby_online_riders

    async def too_early(redis, lat, lng, radius_km):
        found = await look_around(redis, lat, lng, radius_km)
        if radius_km == engine.reach_km("surge") and not found:  # the last look before the decision
            await ping(client, rider, rest["lat"], rest["lng"])
            assert await serve_riders_once() == 1  # looks for work, and is told that nobody is waiting
        return found

    ((_, job),) = await get_redis().xrange(keys.DISPATCH_STREAM)
    with monkeypatch.context() as at_that_moment:
        at_that_moment.setattr(engine, "nearby_online_riders", too_early)
        await run_job(job)
    assert await open_offers(client, rider) == []
    await asyncio.sleep(0.6)
    assert await retry_once() == 1
    assert [o["order_id"] for o in await open_offers(client, rider)] == [order["id"]]


async def test_nobody_searches_for_an_order_that_is_taken_care_of(client, monkeypatch):
    a = await actors(client, riders=1)
    rider, rest, cust = a["riders"][0], a["restaurants"][0], a["customers"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order, cancelled = await ready_order(client, cust, rest), await ready_order(client, cust, rest)
    offer = await dispatch_order(uuid.UUID(order["id"]))
    assert (await set_status(client, cancelled, rest, "CANCELLED")).status_code == 200

    async def no_need(*_: object) -> None:
        raise AssertionError("searched for riders")

    monkeypatch.setattr(engine, "nearby_online_riders", no_need)
    assert (await dispatch_order(uuid.UUID(order["id"]))).outcome == "already_offered"
    assert (await accept(client, rider, offer.offer_id)).status_code == 200
    for done in (order, cancelled):
        assert (await dispatch_order(uuid.UUID(done["id"]))).outcome == "not_needed"
    assert (await dispatch_order(uuid.uuid4())).outcome == "missing"


# ---------- one job per order, however long the queue is


async def test_an_order_is_queued_once_and_never_misses_a_change(client):
    order_id, redis = str(uuid.uuid4()), get_redis()
    await queue.ensure_group(redis)
    assert await queue.enqueue(redis, order_id, "ready") is True
    assert await queue.enqueue(redis, order_id, "offer_expired") is False  # its job is still waiting, and will see that
    ((message, job),) = await queue.read_jobs(redis, "a worker", 10)
    await queue.begin(redis, job["order_id"])
    assert await queue.enqueue(redis, order_id, "offer_declined") is True  # the search under way may not see this one
    await queue.done(redis, order_id, job=message)
    assert [j["reason"] for _, j in await queue.read_jobs(redis, "a worker", 10)] == ["offer_declined"]


async def make_the_jobs_older(seconds: float) -> None:
    """As if every job on the queue had been put there so long ago."""
    redis = get_redis()
    jobs = await redis.xrange(keys.DISPATCH_STREAM)
    for message, job in jobs:
        at = f"{float(job['at']) - seconds:.3f}"
        await redis.xadd(keys.DISPATCH_STREAM, {**job, "at": at})
        await redis.xdel(keys.DISPATCH_STREAM, message)
        await redis.zadd(keys.DISPATCH_QUEUED, {job["order_id"]: float(at)})
    await sql("UPDATE orders SET ready_at = ready_at - make_interval(secs => :age)", age=seconds)


async def test_a_long_queue_is_not_made_longer(client):
    """Orders come in and no worker keeps up, or there is none for a while. Nobody has looked at these for five minutes,
    and still none of them is lost: they are on the queue. Queueing them again would only make it worse."""
    a = await actors(client, riders=30, restaurants=3, customers=5)
    await everybody_online(client, a)
    orders = await orders_at_once(client, a, 40)
    await make_the_jobs_older(300)
    for _ in range(5):
        assert await recover_once() == 0
        for order in orders[:10]:
            await queue.enqueue(get_redis(), order["id"], "ready")
    assert await get_redis().xlen(keys.DISPATCH_STREAM) == 40
    waiting = (await client.get("/api/ops/dispatch", headers=auth(an_admin()))).json()["queue"]
    assert waiting["orders_queued"] == 40 and waiting["riders_waiting"] == 30 and waiting["oldest_queued_seconds"] > 299
    async with workers(2):
        await seconds_until_offered(orders, within=10)
    counts = await today(client)
    assert counts["searches"] == 40 and counts["lost_orders_found"] == 0 and await searches_per_order() == [1] * 40, counts
    assert await get_redis().zcard(keys.DISPATCH_QUEUED) == await get_redis().zcard(keys.DISPATCH_WORKING) == 0


async def test_far_more_orders_than_riders_cause_no_storm_of_searches(client):
    """A busy evening. While every rider has their hands full, each order is searched for once and after that only glanced
    at, and somebody else's new order is not held up by them. Then whoever delivers gets the next one."""
    a, elsewhere = await actors(client, riders=4, restaurants=2, customers=5, capacity=1), await actors(client, riders=1)
    await everybody_online(client, a)
    await everybody_online(client, elsewhere)
    riders = {rider["id"]: rider for rider in a["riders"]}
    carried = []
    for order in await orders_at_once(client, a, 4):
        offer = await dispatch_order(uuid.UUID(order["id"]))
        carried.append((order, riders[str(offer.rider_id)]))
        assert (await accept(client, carried[-1][1], offer.offer_id)).status_code == 200
    await clear_queue()

    async def deliver(order: dict, rider: dict) -> None:
        for status in ("PICKED_UP", "DELIVERED"):
            assert (await set_status(client, order, rider, status)).status_code == 200

    async def ride(order: dict, rider: dict) -> None:
        await deliver(order, rider)
        while True:
            for offer in await open_offers(client, rider):
                assert (await accept(client, rider, offer["offer_id"])).status_code == 200
                await deliver({"id": offer["order_id"]}, rider)
            await asyncio.sleep(0.05)

    async with workers(2):
        orders = await orders_at_once(client, a, 20)
        await asyncio.sleep(3)
        new = await ready_order(client, elsewhere["customers"][0], elsewhere["restaurants"][0])
        assert await seconds_until_offered([new], within=5) < 1
        counts = await today(client)
        assert counts["searches"] == 4 + 20 + 1 and counts["no_rider"] == 20 and counts["glances"] >= 20, counts

        riding = [asyncio.create_task(ride(order, rider)) for order, rider in carried]
        await seconds_until_offered(orders, within=20)
        await asyncio.sleep(0.5)
        for task in riding:
            task.cancel()
    counts = await today(client)
    assert counts["searches"] <= 25 + 3 * 20, counts
    async with session_factory()() as s:
        assert await s.scalar(select(func.count()).where(Order.status == "DELIVERED")) == 24
        assert await s.scalar(select(func.count(Offer.id))) == 25  # nobody was asked in vain


# ---------- no order is lost


async def lost(*_: object) -> None:
    return None


async def test_an_order_whose_job_never_reached_the_queue_is_found_within_seconds(client, monkeypatch):
    """READY is saved, then the API dies or Redis is away. The rider has been online all along, so nothing else comes to
    the rescue: only the READY order in Postgres is left to say that something is missing."""
    a = await actors(client, riders=1)
    rider, rest = a["riders"][0], a["restaurants"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    async with workers(2):
        await riders_served()
        with monkeypatch.context() as outage:
            outage.setattr(service, "run_after_commit", lost)
            order = await ready_order(client, a["customers"][0], rest)
        assert await seconds_until_offered([order], within=8) < 5
    counts = await today(client)
    assert counts["lost_orders_found"] == 1 and counts["searches"] == 1, counts


@pytest.mark.parametrize("then", ["it is on the queue again", "somebody else has been asked already"])
async def test_an_order_whose_offer_was_just_closed_is_not_taken_for_lost(client, then):
    """The offer is closed in Postgres, and the order is on the queue a moment later. Whoever looks for lost orders between
    the two finds one that nobody has and nobody is going to look at: a false alarm, once, in a load run."""
    a = await actors(client, riders=2)
    await everybody_online(client, a)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    await dispatch_order(uuid.UUID(order["id"]))
    await clear_queue()
    await sql("UPDATE offers SET status = 'EXPIRED', responded_at = now(), close_reason = 'timeout'")
    await sql("UPDATE orders SET ready_at = now() - interval '31 seconds', last_dispatch_at = now() - interval '30 seconds'")

    async def a_moment_later() -> None:
        await asyncio.sleep(0.1)
        if then == "it is on the queue again":
            await queue.enqueue(get_redis(), order["id"], "offer_expired")
        else:
            assert (await dispatch_order(uuid.UUID(order["id"]))).outcome == "offered"

    found, _ = await asyncio.gather(recover_once(), a_moment_later())
    assert found == 0 and (await today(client))["lost_orders_found"] == 0


async def test_a_worker_that_dies_with_its_jobs_loses_no_order(client):
    """One it had begun with, one it had only read, and one it never saw."""
    a = await actors(client, riders=5)
    await everybody_online(client, a)
    begun, only_read, untouched = [await ready_order(client, a["customers"][0], a["restaurants"][0]) for _ in range(3)]
    redis = get_redis()
    await make_the_jobs_older(4)
    await queue.ensure_group(redis)
    assert len(await queue.read_jobs(redis, "died a moment later", 2)) == 2
    await queue.begin(redis, begun["id"])
    assert await recover_once() == 0  # as far as anybody can tell, it is still busy with them

    long_ago = time.time() - 15  # and that is ten seconds more than the oldest job still waiting there
    await redis.zadd(keys.DISPATCH_WORKING, {begun["id"]: long_ago})
    await redis.zadd(keys.DISPATCH_QUEUED, {only_read["id"]: long_ago})
    assert await recover_once() == 2
    assert await recover_once() == 0
    left = [job["order_id"] for _, job in await redis.xrange(keys.DISPATCH_STREAM)][2:]
    assert left[0] == untouched["id"] and set(left[1:]) == {begun["id"], only_read["id"]}
    async with workers(2):
        assert await seconds_until_offered([begun, only_read, untouched], within=5) < 2
    assert await searches_per_order() == [1, 1, 1]


async def test_the_name_of_a_worker_that_is_gone_is_forgotten_but_not_with_a_job_in_its_hands(client):
    """Every restart brings a new name, and nobody else would ever take the old ones off the list."""
    redis = get_redis()
    await queue.ensure_group(redis)
    await queue.read_jobs(redis, "gone", count=1, block_ms=1)
    await queue.enqueue(redis, uuid.uuid4(), "ready")
    assert len(await queue.read_jobs(redis, "gone with a job", count=1)) == 1
    await asyncio.sleep(1)
    await queue.read_jobs(redis, "alive", count=1, block_ms=1)
    await queue.forget_gone_workers(redis, idle_ms=900)
    left = await redis.xinfo_consumers(keys.DISPATCH_STREAM, keys.DISPATCH_GROUP)
    assert {worker["name"] for worker in left} == {"gone with a job", "alive"}


async def test_jobs_wait_for_a_worker_to_come_back(client):
    a = await actors(client, riders=6)
    await everybody_online(client, a)
    async with workers(1):
        before = await orders_at_once(client, a, 2)
        await seconds_until_offered(before, within=5)
    meanwhile = await orders_at_once(client, a, 5)  # nobody is there to look at them
    async with workers(1):
        assert await seconds_until_offered(meanwhile, within=5) < 2
    assert await searches_per_order() == [1] * 7


async def test_a_worker_that_stood_still_loses_nothing_and_goes_on_at_once(client, monkeypatch):
    """A paused container, or a machine that slept. It was waiting for the next job, and Redis answered while it could not
    listen. When it goes on, the read counts as timed out and the answer is thrown away, with jobs that are this worker's
    now. Their orders waited ten seconds, and all the others one second, because the worker slept after the error."""
    a = await actors(client, riders=3)
    await everybody_online(client, a)
    orders = await orders_at_once(client, a, 2)
    read_jobs, never_heard_of, at = queue.read_jobs, [], {}

    async def standing_still(*args: object, **more: object) -> list:
        if never_heard_of:
            at.setdefault("asked again", time.perf_counter())
        jobs = await read_jobs(*args, **more)
        if jobs and not never_heard_of:
            never_heard_of.extend(jobs)
            at["broke off"] = time.perf_counter()
            raise RedisTimeoutError("Timeout reading from redis:6379")
        return jobs

    monkeypatch.setattr(queue, "read_jobs", standing_still)
    async with workers(1):
        await seconds_until_offered(orders, within=5)
        later = await ready_order(client, a["customers"][0], a["restaurants"][0])
        await seconds_until_offered([later], within=5)
    assert at["asked again"] - at["broke off"] < 0.5
    assert len(never_heard_of) == 2 and await searches_per_order() == [1, 1, 1]
    assert (await get_redis().xpending(keys.DISPATCH_STREAM, keys.DISPATCH_GROUP))["pending"] == 0


async def test_a_search_that_breaks_off_is_repeated_soon(client, monkeypatch):
    a = await actors(client, riders=1)
    await everybody_online(client, a)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    look_around, looks = engine.nearby_online_riders, []

    async def the_connection_died(*args: object) -> list:
        looks.append(args)
        if len(looks) == 1:
            raise RedisTimeoutError("Timeout reading from redis:6379")
        return await look_around(*args)

    monkeypatch.setattr(engine, "nearby_online_riders", the_connection_died)
    async with workers(1):
        assert await seconds_until_offered([order], within=5) < 1.5


async def test_waiting_orders_that_lost_their_retries_do_not_flood_the_queue(client):
    """Redis comes back without its data on a busy evening. The orders that already found nobody go to the slow lane."""
    a = await actors(client, riders=1)
    waiting = await orders_at_once(client, a, 5)
    for order in waiting:
        assert (await dispatch_order(uuid.UUID(order["id"]))).outcome == "no_rider"
    new = await ready_order(client, a["customers"][0], a["restaurants"][0])
    await get_redis().flushdb()
    await sql("UPDATE orders SET ready_at = now() - interval '20 seconds', last_dispatch_at = last_dispatch_at - interval '20 seconds'")
    assert await recover_once() == 6
    assert [job["order_id"] for _, job in await get_redis().xrange(keys.DISPATCH_STREAM)] == [new["id"]]
    assert set(await queue.due_retries(get_redis())) == {order["id"] for order in waiting}


# ---------- what the numbers say


async def test_the_numbers_show_whether_work_is_wasted(client):
    a = await actors(client, riders=2)
    await everybody_online(client, a)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    for _ in range(3):
        await dispatch_order(uuid.UUID(order["id"]))
    speed = (await client.get("/api/ops/dispatch", headers=auth(an_admin()))).json()
    assert set(speed["today"]) == set(COUNTED)
    assert (speed["today"]["searches"], speed["today"]["offered"], speed["today"]["already_offered"]) == (1, 1, 2)
    assert set(speed["all_first_offers_ms"]) == {"p50", "p95", "p99", "max"}


@pytest.mark.parametrize("on_list", [keys.DISPATCH_QUEUED, keys.DISPATCH_WORKING, keys.DISPATCH_DELAYED])
async def test_an_order_on_any_list_is_not_lost(client, on_list):
    here, nowhere = str(uuid.uuid4()), str(uuid.uuid4())
    await get_redis().zadd(on_list, {here: time.time()})
    assert await queue.planned(get_redis(), [here, nowhere]) == {here}
