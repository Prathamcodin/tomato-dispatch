"""Dispatch under concurrency (G1): the safety guarantees, tested with real races."""

import asyncio
import logging
import random
import time
import uuid

import asyncpg
import pytest
from sqlalchemy import delete, false, func, select, text, update

from app.core import keys
from app.core.db import close_db, session_factory
from app.core.geo import offset_point
from app.core.redis import get_redis
from app.dispatch import engine, queue
from app.dispatch.engine import dispatch_order, retry_delay, work_for
from app.dispatch.timing import STAGES
from app.dispatch.worker import expire_offers, presence_once, reconcile_once, retry_once, run_job, run_worker, serve_riders_once
from app.models import Offer, Order, OrderEvent, Rider
from app.orders.service import cancel_unpaid
from app.riders.locations import everybody_online, nearby_online_riders, place_at_start, sweep_offline
from tests.helpers import (
    accept,
    actors,
    an_admin,
    auth,
    clear_queue,
    give,
    open_offers,
    pay,
    ping,
    place,
    put_restaurant_at,
    ready_order,
    set_status,
    sql,
)


async def offers_for(order_id: str) -> list[Offer]:
    async with session_factory()() as s:
        return list((await s.scalars(select(Offer).where(Offer.order_id == uuid.UUID(order_id)))).all())


async def test_who_is_near_and_who_is_online(client):
    """The nearest first. Nobody who went quiet, even while the sweeper has not noticed, and who never pinged is marked."""
    far, near, quiet, away, placed = (await actors(client, riders=5))["riders"]
    lat, lng, km = 12.9, 77.6, 1 / 111.2
    for rider, distance in ((far, 3), (near, 1), (quiet, 0), (away, 9)):
        await ping(client, rider, lat + distance * km, lng)
    await place_at_start(get_redis(), [(uuid.UUID(placed["id"]), lat + 2 * km, lng)])  # as the test hook does
    await get_redis().zadd(keys.RIDERS_SEEN, {quiet["id"]: time.time() - 61})

    found = await nearby_online_riders(get_redis(), lat, lng, 8)
    assert [(str(r.id), round(r.distance_km, 1), r.at_start) for r in found] == [(near["id"], 1, False), (placed["id"], 2, True), (far["id"], 3, False)]
    assert (found[0].lat, found[0].lng) == pytest.approx((lat + km, lng), abs=1e-4)
    assert await nearby_online_riders(get_redis(), -lat, lng, 8) == []

    online = await everybody_online(get_redis())
    assert set(online) == {rider["id"] for rider in (far, near, away, placed)}
    assert online[near["id"]] == {"lat": lat + km, "lng": lng, "speed_kmh": 0.0}


async def test_the_map_shows_every_rider_of_a_big_city(client):
    """They come in pages of a few hundred."""
    city = {str(uuid.uuid4()): time.time() for _ in range(1_700)}
    async with get_redis().pipeline(transaction=False) as pipe:
        pipe.zadd(keys.RIDERS_SEEN, city)
        for rider in city:
            pipe.hset(keys.rider_location(rider), mapping={"lat": 12.9, "lng": 77.6, "speed_kmh": 21.04})
        await pipe.execute()
    online = await everybody_online(get_redis())
    assert set(online) == set(city) and {rider["speed_kmh"] for rider in online.values()} == {21.0}


async def test_a_search_is_not_held_up_by_new_database_connections(client, monkeypatch):
    """The first time a connection has to do with a type that the driver does not know, such as uuid[], it stops to ask Postgres
    about it. In a rush that took longer than the search itself, and after a restart all of the worker's connections are new."""
    questions, ask = [], asyncpg.Connection._introspect_types

    async def introspect(self, *args):
        questions.append(args)
        return await ask(self, *args)

    monkeypatch.setattr(asyncpg.Connection, "_introspect_types", introspect)
    a = await actors(client, riders=2)
    rest, cust = a["restaurants"][0], a["customers"][0]
    for rider in a["riders"]:
        await ping(client, rider, rest["lat"], rest["lng"])
    for _ in range(3):  # the third finds two riders who have something already
        order = await ready_order(client, cust, rest)
        await close_db()
        assert (await dispatch_order(uuid.UUID(order["id"]))).outcome == "offered"
    await sql("UPDATE offers SET created_at = created_at - interval '1 minute'")
    await get_redis().zadd(keys.RIDERS_SEEN, {rider["id"]: time.time() - 61 for rider in a["riders"]})
    await close_db()
    await presence_once()
    assert not await open_offers(client, a["riders"][0]) and not questions


async def test_nearest_free_rider_gets_the_offer(client):
    a = await actors(client, riders=3)
    rest, cust = a["restaurants"][0], a["customers"][0]
    far, near, mid = a["riders"]
    await ping(client, far, rest["lat"] + 0.03, rest["lng"])
    await ping(client, near, rest["lat"] + 0.002, rest["lng"])
    await ping(client, mid, rest["lat"] + 0.01, rest["lng"])
    order = await ready_order(client, cust, rest)

    result = await dispatch_order(uuid.UUID(order["id"]))
    assert result.outcome == "offered"
    assert str(result.rider_id) == near["id"]
    r = await client.get(f"/api/riders/{near['id']}/offers", headers=auth(near))
    assert [o["order_id"] for o in r.json()["offers"]] == [order["id"]]


async def test_twenty_parallel_dispatches_of_one_order_create_one_offer(client):
    a = await actors(client, riders=5)
    rest, cust = a["restaurants"][0], a["customers"][0]
    for i, rider in enumerate(a["riders"]):
        await ping(client, rider, rest["lat"] + 0.001 * i, rest["lng"])
    order = await ready_order(client, cust, rest)

    results = await asyncio.gather(*[dispatch_order(uuid.UUID(order["id"])) for _ in range(20)])
    assert sum(r.outcome == "offered" for r in results) == 1
    pending = [o for o in await offers_for(order["id"]) if o.status == "PENDING"]
    assert len(pending) == 1


async def test_parallel_accepts_of_one_offer_have_exactly_one_winner(client):
    a = await actors(client, riders=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    await dispatch_order(uuid.UUID(order["id"]))
    offer = (await client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider))).json()["offers"][0]

    responses = await asyncio.gather(
        *[client.post(f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept", headers=auth(rider)) for _ in range(10)]
    )
    assert sorted(r.status_code for r in responses).count(200) == 1
    async with session_factory()() as s:
        db_order = await s.get(Order, uuid.UUID(order["id"]))
        db_rider = await s.get(Rider, uuid.UUID(rider["id"]))
    assert str(db_order.rider_id) == rider["id"]
    assert db_rider.active_orders == 1


async def test_other_riders_cannot_accept_someone_elses_offer(client):
    a = await actors(client, riders=2)
    rest, cust = a["restaurants"][0], a["customers"][0]
    first, second = a["riders"]
    await ping(client, first, rest["lat"], rest["lng"])
    await ping(client, second, rest["lat"] + 0.01, rest["lng"])
    order = await ready_order(client, cust, rest)
    await dispatch_order(uuid.UUID(order["id"]))
    offer = (await client.get(f"/api/riders/{first['id']}/offers", headers=auth(first))).json()["offers"][0]

    stolen = await client.post(f"/api/riders/{second['id']}/offers/{offer['offer_id']}/accept", headers=auth(second))
    assert stolen.status_code == 404
    impersonated = await client.post(f"/api/riders/{first['id']}/offers/{offer['offer_id']}/accept", headers=auth(second))
    assert impersonated.status_code == 403


async def test_accept_after_the_30_seconds_is_rejected_and_the_order_moves_on(client):
    a = await actors(client, riders=2)
    rest, cust = a["restaurants"][0], a["customers"][0]
    slow, backup = a["riders"]
    await ping(client, slow, rest["lat"], rest["lng"])
    await ping(client, backup, rest["lat"] + 0.01, rest["lng"])
    order = await ready_order(client, cust, rest)
    first = await dispatch_order(uuid.UUID(order["id"]))
    assert str(first.rider_id) == slow["id"]

    # Time passes: the deadline is in the past, but the sweeper has not run yet.
    async with session_factory()() as s, s.begin():
        await s.execute(update(Offer).where(Offer.id == first.offer_id).values(expires_at=func.now() - text("interval '1 second'")))

    late = await client.post(f"/api/riders/{slow['id']}/offers/{first.offer_id}/accept", headers=auth(slow))
    assert late.status_code == 409
    assert late.json()["error"]["code"] == "OFFER_EXPIRED"

    second = await dispatch_order(uuid.UUID(order["id"]))
    assert second.outcome == "offered" and str(second.rider_id) == backup["id"]
    accepted = await client.post(f"/api/riders/{backup['id']}/offers/{second.offer_id}/accept", headers=auth(backup))
    assert accepted.status_code == 200
    again = await client.post(f"/api/riders/{slow['id']}/offers/{first.offer_id}/accept", headers=auth(slow))
    assert again.status_code == 409


async def test_expiry_sweeper_hands_the_order_to_the_next_rider(client):
    a = await actors(client, riders=2)
    rest, cust = a["restaurants"][0], a["customers"][0]
    first, second = a["riders"]
    await ping(client, first, rest["lat"], rest["lng"])
    await ping(client, second, rest["lat"] + 0.01, rest["lng"])
    order = await ready_order(client, cust, rest)
    offered = await dispatch_order(uuid.UUID(order["id"]))
    async with session_factory()() as s, s.begin():
        await s.execute(update(Offer).where(Offer.id == offered.offer_id).values(expires_at=func.now() - text("interval '1 second'")))

    expired = await expire_offers("expires_at <= clock_timestamp()", "timeout")
    assert [str(r.id) for r in expired] == [str(offered.offer_id)]
    nxt = await dispatch_order(uuid.UUID(order["id"]))
    assert str(nxt.rider_id) == second["id"]


async def test_a_full_rider_is_never_offered_more(client):
    a = await actors(client, riders=1, capacity=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    one = await ready_order(client, cust, rest)
    two = await ready_order(client, cust, rest)

    results = await asyncio.gather(dispatch_order(uuid.UUID(one["id"])), dispatch_order(uuid.UUID(two["id"])))
    assert sorted(r.outcome for r in results) == ["no_rider", "offered"]
    offered = next(r for r in results if r.outcome == "offered")
    r = await client.post(f"/api/riders/{rider['id']}/offers/{offered.offer_id}/accept", headers=auth(rider))
    assert r.status_code == 200
    other = two if offered.offer_id in [o.id for o in await offers_for(one["id"])] else one
    again = await dispatch_order(uuid.UUID(other["id"]))
    assert again.outcome == "no_rider"


async def test_a_rider_with_a_free_slot_gets_a_second_unrelated_order(client):
    """Capacity 2 means two orders, even when the second one is not on the same route."""
    a = await actors(client, riders=1, restaurants=2, capacity=2)
    cust, rider = a["customers"][0], a["riders"][0]
    for i, rest in enumerate(a["restaurants"]):
        await put_restaurant_at(rest, 12.96 + 0.03 * i, 77.59)  # about 3.3 km apart
    await ping(client, rider, 12.96, 77.59)

    for rest in a["restaurants"]:
        await give(client, await ready_order(client, cust, rest), rider)
    third = await ready_order(client, cust, a["restaurants"][0])
    assert (await dispatch_order(uuid.UUID(third["id"]))).outcome == "no_rider"


async def test_an_idle_rider_beats_a_closer_one_who_is_busy_elsewhere(client):
    a = await actors(client, riders=2, restaurants=2, capacity=2)
    cust, (busy, idle), (north, south) = a["customers"][0], a["riders"], a["restaurants"]
    await put_restaurant_at(south, 12.96, 77.59)
    await put_restaurant_at(north, 12.99, 77.59)
    await ping(client, busy, 12.96, 77.59)
    await give(client, await ready_order(client, cust, south, drop=(12.93, 77.59)), busy)

    # The busy rider passes right by the second kitchen, but first has to go 6.7 km the other way. The idle
    # one is 3.9 km out, beyond the first circle we search.
    await ping(client, busy, 12.989, 77.59)
    await ping(client, idle, 13.025, 77.59)
    order = await ready_order(client, cust, north, drop=(13.01, 77.59))
    assert str((await dispatch_order(uuid.UUID(order["id"]))).rider_id) == idle["id"]


async def test_two_orders_on_one_route_go_to_one_rider(client):
    """Batching: same kitchen, neighbouring customers, one rider already collecting there."""
    a = await actors(client, riders=2, restaurants=1, capacity=2)
    cust, (first, other), rest = a["customers"][0], a["riders"], a["restaurants"][0]
    await put_restaurant_at(rest, 12.97, 77.59)
    await ping(client, first, 12.971, 77.59)
    await ping(client, other, 12.985, 77.59)
    await give(client, await ready_order(client, cust, rest, drop=(12.99, 77.60)), first)
    second = await ready_order(client, cust, rest, drop=(12.992, 77.601))
    result = await dispatch_order(uuid.UUID(second["id"]))
    assert str(result.rider_id) == first["id"] and result.offer["batched"]
    assert (await accept(client, first, result.offer_id)).status_code == 200
    # The rider app gets one combined plan: both pickups, then both drops.
    route = (await client.get(f"/api/riders/{first['id']}", headers=auth(first))).json()["route"]
    assert [stop["type"] for stop in route] == ["pickup", "pickup", "drop", "drop"]


async def test_a_free_rider_behind_seventy_full_ones_gets_the_order(client):
    """The nearest riders may all be full. The search must not stop there."""
    a = await actors(client, riders=71)
    rest, cust, (*crowd, free) = a["restaurants"][0], a["customers"][0], a["riders"]
    async with session_factory()() as s, s.begin():
        await s.execute(update(Rider).where(Rider.id != uuid.UUID(free["id"])).values(active_orders=2))
    await asyncio.gather(*[ping(client, r, rest["lat"] + 0.00001 * i, rest["lng"]) for i, r in enumerate(crowd)])
    for km_away in (2, 7):  # close by, and beyond the first circle we search
        await ping(client, free, rest["lat"] + km_away / 111.2, rest["lng"])
        order = await ready_order(client, cust, rest)
        await give(client, order, free)


async def test_test_runs_in_the_same_place_do_not_take_each_others_riders(client):
    """Each call of the test hook is a fleet of its own: orders left waiting by one run are not its successor's problem."""
    old, new = await actors(client, riders=1), await actors(client, riders=2)
    (idle,), (near, far) = old["riders"], new["riders"]
    for rest in (old["restaurants"][0], new["restaurants"][0]):
        await put_restaurant_at(rest, 12.97, 77.59)
    left_over = await ready_order(client, old["customers"][0], old["restaurants"][0])
    assert (await dispatch_order(uuid.UUID(left_over["id"]))).outcome == "no_rider"

    await ping(client, near, 12.971, 77.59)
    await ping(client, far, 12.98, 77.59)
    await ping(client, idle, 12.97, 77.59)  # nearest of all, but from the old run
    assert (await work_for(uuid.UUID(near["id"])))[1] == []
    order = await ready_order(client, new["customers"][0], new["restaurants"][0])
    await give(client, order, near)
    await give(client, left_over, idle)
    # A rider created on their own has no fleet and can help anybody.
    helper = (await client.post("/api/eval/actors", json={"riders": 1})).json()["riders"][0]
    await ping(client, helper, 12.97, 77.59)
    await give(client, await ready_order(client, new["customers"][0], new["restaurants"][0], drop=(12.90, 77.50)), helper)


async def test_an_order_that_waited_goes_before_a_new_one(client):
    a = await actors(client, riders=1, capacity=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    current = await ready_order(client, cust, rest)
    await give(client, current, rider)
    waiting = await ready_order(client, cust, rest)
    assert (await dispatch_order(uuid.UUID(waiting["id"]))).outcome == "no_rider"
    for status in ("PICKED_UP", "DELIVERED"):
        assert (await set_status(client, current, rider, status)).status_code == 200

    # A brand-new order is dispatched first, and hands the rider to the one that has been waiting.
    new = await ready_order(client, cust, rest)
    result = await dispatch_order(uuid.UUID(new["id"]))
    assert result.outcome == "gave_way" and result.order_id == uuid.UUID(waiting["id"])
    assert [o["order_id"] for o in await open_offers(client, rider)] == [waiting["id"]]


async def test_a_waiting_order_is_served_the_moment_a_rider_is_free(client):
    """Not at its next retry: here the retry is a minute away."""
    a = await actors(client, riders=2, capacity=1)
    rest, cust, (busy, sleeper) = a["restaurants"][0], a["customers"][0], a["riders"]
    await ping(client, busy, rest["lat"], rest["lng"])
    current = await ready_order(client, cust, rest)
    await give(client, current, busy)
    first, second = [await ready_order(client, cust, rest) for _ in range(2)]
    for order in (first, second):
        assert (await dispatch_order(uuid.UUID(order["id"]))).outcome == "no_rider"
    await get_redis().flushdb()  # forget every queued job and retry
    await get_redis().zadd(keys.DISPATCH_DELAYED, {o["id"]: time.time() + 60 for o in (first, second)})

    async def seconds_until_offered(rider: dict) -> tuple[float, str]:
        started = time.time()
        while time.time() - started < 5:
            if found := await open_offers(client, rider):
                return time.time() - started, found[0]["order_id"]
            await asyncio.sleep(0.05)
        raise AssertionError("no offer within 5 s")

    stop = asyncio.Event()
    worker = asyncio.create_task(run_worker(stop))
    try:
        await ping(client, busy, rest["lat"], rest["lng"])
        for status in ("PICKED_UP", "DELIVERED"):
            await set_status(client, current, busy, status)
        delivered, order_id = await seconds_until_offered(busy)
        assert order_id == first["id"] and delivered < 2
        await ping(client, sleeper, rest["lat"], rest["lng"])  # their first ping: they come online
        came_online, order_id = await seconds_until_offered(sleeper)
        assert order_id == second["id"] and came_online < 2
    finally:
        stop.set()
        await worker


async def test_dispatchers_competing_for_the_same_riders_do_not_deadlock(client):
    """More orders than riders, from kitchens that rank the riders in different orders: every dispatcher finds
    riders already taken, or an older order that wants the same one, at the same time as all the others."""
    a = await actors(client, riders=8, restaurants=4, customers=4, capacity=1)
    corners = [(12.96, 77.58), (12.96, 77.60), (12.98, 77.58), (12.98, 77.60)]
    for rest, (lat, lng) in zip(a["restaurants"], corners, strict=True):
        await put_restaurant_at(rest, lat, lng)
    for i, rider in enumerate(a["riders"]):
        lat, lng = corners[i % 4]
        await ping(client, rider, lat + 0.001 * (i // 4), lng)
    orders = [await ready_order(client, a["customers"][i % 4], a["restaurants"][i % 4]) for i in range(24)]

    for _ in range(3):
        for _ in range(6):  # a dispatcher may step back for an older order; the next pass serves it
            results = await asyncio.gather(*[dispatch_order(uuid.UUID(o["id"])) for o in orders], return_exceptions=True)
            errors = [r for r in results if isinstance(r, Exception)]
            assert not errors, f"{len(errors)} dispatches failed: {str(errors[0])[:200]}"
            async with session_factory()() as s:
                taken = (await s.scalars(select(Offer.rider_id).where(Offer.status == "PENDING"))).all()
            assert len(taken) == len(set(taken)), "a rider with one slot got two offers"
            if len(taken) == 8:
                break
        assert len(taken) == 8, "a free rider was left without an offer"
        async with session_factory()() as s, s.begin():
            await s.execute(delete(Offer))


async def test_accept_at_the_same_moment_as_the_expiry_sweeper(client):
    """The sweeper has expired the offer but not committed yet when the accept arrives."""
    a = await actors(client, riders=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    offer_id = (await dispatch_order(uuid.UUID(order["id"]))).offer_id

    async with session_factory()() as sweeper, sweeper.begin():
        await sweeper.execute(update(Offer).where(Offer.id == offer_id).values(status="EXPIRED", close_reason="timeout"))
        accept = asyncio.create_task(client.post(f"/api/riders/{rider['id']}/offers/{offer_id}/accept", headers=auth(rider)))
        await asyncio.sleep(0.4)  # the accept now holds the order and waits for the offer
        sweeper.add(OrderEvent(order_id=uuid.UUID(order["id"]), type="offer_expired", data={"reason": "timeout"}))
        await sweeper.flush()
    response = await asyncio.wait_for(accept, timeout=10)
    assert response.status_code == 409 and response.json()["error"]["code"] == "OFFER_EXPIRED"
    assert (await client.get(f"/api/orders/{order['id']}", headers=auth(cust))).json()["rider_id"] is None

async def test_offline_riders_are_skipped(client):
    a = await actors(client, riders=2)
    rest, cust = a["restaurants"][0], a["customers"][0]
    silent, active = a["riders"]
    await ping(client, silent, rest["lat"], rest["lng"])
    await ping(client, active, rest["lat"] + 0.02, rest["lng"])
    # The nearest rider's last ping was 61 seconds ago.
    await get_redis().zadd(keys.RIDERS_SEEN, {silent["id"]: time.time() - 61})

    order = await ready_order(client, cust, rest)
    result = await dispatch_order(uuid.UUID(order["id"]))
    assert str(result.rider_id) == active["id"]
    assert await sweep_offline(get_redis()) == [silent["id"]]
    status = (await client.get(f"/api/riders/{silent['id']}", headers=auth(silent))).json()
    assert status["status"] == "offline"


async def test_many_orders_many_riders_three_workers_no_double_assignment(client):
    """A small version of the brief's load scenario: 3 dispatch workers, riders racing to accept."""
    a = await actors(client, riders=12, restaurants=3, customers=6, capacity=2)
    riders, rests, custs = a["riders"], a["restaurants"], a["customers"]
    for rider in riders:
        rest = random.choice(rests)
        await ping(client, rider, rest["lat"] + random.uniform(-0.01, 0.01), rest["lng"] + random.uniform(-0.01, 0.01))

    stop = asyncio.Event()
    workers = [asyncio.create_task(run_worker(stop)) for _ in range(3)]
    accepted: dict[str, list[str]] = {}

    async def rider_bot(rider: dict) -> None:
        while not stop.is_set():
            r = await client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider))
            for offer in r.json()["offers"]:
                await asyncio.sleep(random.uniform(0, 0.05))
                # Every offer is accepted twice in parallel, to provoke races.
                results = await asyncio.gather(
                    *[client.post(f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept", headers=auth(rider)) for _ in range(2)]
                )
                for res in results:
                    if res.status_code == 200:
                        accepted.setdefault(offer["order_id"], []).append(rider["id"])
            await asyncio.sleep(0.25)

    bots = [asyncio.create_task(rider_bot(r)) for r in riders]
    try:
        orders = await asyncio.gather(*[ready_order(client, random.choice(custs), random.choice(rests)) for _ in range(30)])
        deadline = time.time() + 40
        while time.time() < deadline:
            async with session_factory()() as s:
                assigned = await s.scalar(select(func.count()).select_from(Order).where(Order.rider_id.is_not(None)))
            if assigned >= min(len(orders), len(riders) * 2):
                break
            await asyncio.sleep(0.2)
    finally:  # also when something above went wrong: they would run on for ever
        stop.set()
        await asyncio.gather(*bots, *workers, return_exceptions=True)

    assert all(len(set(rs)) == 1 and len(rs) == 1 for rs in accepted.values()), "an order was accepted twice"
    async with session_factory()() as s:
        over = await s.scalar(select(func.count()).select_from(Rider).where(Rider.active_orders > Rider.capacity))
        doubles = await s.scalar(
            select(func.count()).select_from(
                select(Offer.order_id).where(Offer.status == "ACCEPTED").group_by(Offer.order_id).having(func.count() > 1).subquery()
            )
        )
        rows = (await s.execute(select(Order.id, Order.rider_id).where(Order.rider_id.is_not(None)))).all()
        loads = dict((await s.execute(select(Rider.id, Rider.active_orders))).all())
    assert over == 0 and doubles == 0
    assert len(rows) == 24  # 12 riders x capacity 2: every slot filled, none overfilled
    per_rider: dict = {}
    for _, rider_id in rows:
        per_rider[rider_id] = per_rider.get(rider_id, 0) + 1
    assert all(per_rider[rid] == loads[rid] <= 2 for rid in per_rider)
    for order_id, rider_id in rows:
        assert accepted[str(order_id)] == [str(rider_id)]


async def test_delivery_frees_the_rider(client):
    a = await actors(client, riders=1, capacity=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    result = await dispatch_order(uuid.UUID(order["id"]))
    await client.post(f"/api/riders/{rider['id']}/offers/{result.offer_id}/accept", headers=auth(rider))
    assert (await set_status(client, order, rider, "PICKED_UP")).status_code == 200
    assert (await set_status(client, order, rider, "DELIVERED")).status_code == 200
    status = (await client.get(f"/api/riders/{rider['id']}", headers=auth(rider))).json()
    assert status["active_orders"] == 0
    assert await get_redis().smembers(keys.rider_orders(rider["id"])) == set()


async def test_orders_that_already_have_an_offer_do_not_count_as_waiting(client):
    """12 free riders and 9 orders are not a surge, however many of the 9 are waiting for an answer."""
    a = await actors(client, riders=12, capacity=1)
    cust, rest = a["customers"][0], a["restaurants"][0]
    await put_restaurant_at(rest, 12.97, 77.59)
    for rider in a["riders"]:
        await ping(client, rider, 12.971, 77.59)

    async def ops_view() -> dict:
        view = (await client.get("/api/ops/surge?lat=12.97&lng=77.59", headers=auth(an_admin()))).json()
        (run,) = view.pop("fleets")  # nobody else is around, so the city and this test run have the same numbers
        assert view.pop("scope") == "citywide" and {**run, "area_km": 3.0} == {"fleet": run["fleet"], **view}
        return view

    for asked in range(9):
        order = await ready_order(client, cust, rest)
        free = 12 - asked
        calm = {"level": "normal", "demand": 1, "supply": free, "ratio": round(1 / free, 2)}
        assert await ops_view() == {"area_km": 3.0, **calm}  # ops and the dispatcher count the same way
        result = await dispatch_order(uuid.UUID(order["id"]))
        assert result.outcome == "offered" and result.surge == calm

    # A real shortage still is one: 3 riders left, and 8 orders nobody has been asked about.
    waiting = [await ready_order(client, cust, rest) for _ in range(8)]
    short = {"level": "surge", "demand": 8, "supply": 3, "ratio": 2.67}
    assert await ops_view() == {"area_km": 3.0, **short}
    assert (await dispatch_order(uuid.UUID(waiting[0]["id"]))).surge == short


async def test_an_order_that_waits_for_hours_does_not_keep_the_worker_busy(client):
    """130 leftover orders, each looked at every 10 s for ever, once cost the container a sixth of a CPU core."""
    assert [round(retry_delay(n, 0), 1) for n in (1, 2, 3, 4, 5, 50)] == [2, 3, 4.5, 6.8, 10, 10]
    assert [retry_delay(50, minutes * 60) for minutes in (4, 10, 30, 600)] == [10, 20, 60, 120]

    a = await actors(client, riders=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    order = await ready_order(client, cust, rest)
    await clear_queue()
    await sql("UPDATE orders SET ready_at = now() - interval '100 minutes'")
    result = await dispatch_order(uuid.UUID(order["id"]))
    assert result.outcome == "no_rider" and result.retry_in == 120
    await sql("UPDATE orders SET last_dispatch_at = now() - interval '110 seconds'")
    assert await reconcile_once() == 0  # still waiting for its retry, not forgotten
    await sql("UPDATE orders SET last_dispatch_at = now() - interval '140 seconds'")
    assert await reconcile_once() == 1  # now it is
    # A rider who comes online gets it at once, whenever the next retry would have been.
    await ping(client, rider, rest["lat"], rest["lng"])
    assert await get_redis().zrange(keys.DISPATCH_RIDERS, 0, -1) == [rider["id"]]
    assert await serve_riders_once() == 1
    assert [o["order_id"] for o in await open_offers(client, rider)] == [order["id"]]


async def test_a_grader_who_only_knows_the_given_point_gets_the_nearest_rider(client):
    """The contract does not say where a restaurant is. It once was up to 2 km from the point that was asked for, and the
    rider right there was passed over for one a kilometre away in half of the tries."""
    near, km = {"lat": 28.6139, "lng": 77.2090}, 1 / 111.195
    for _ in range(6):
        a = (await client.post("/api/eval/actors", json={"riders": 2, "restaurants": 3, "customers": 1, "near": near, "rider_capacity": 2})).json()
        here, further = a["riders"]
        await ping(client, here, near["lat"] + 0.1 * km, near["lng"])
        await ping(client, further, near["lat"] - 1.0 * km, near["lng"])
        order = await ready_order(client, a["customers"][0], a["restaurants"][-1], drop=(near["lat"], near["lng"] + 2 * km))
        assert str((await dispatch_order(uuid.UUID(order["id"]))).rider_id) == here["id"]


# ---------- who is in range: one answer for everybody

KITCHEN, KM = (12.97, 77.59), 1 / 111.195


async def orders_at_the_kitchen(client, a: dict, surge: bool) -> list[dict]:
    """One order is calm; three that nobody is asked about, with no rider near, are a surge."""
    await put_restaurant_at(a["restaurants"][0], *KITCHEN)
    return [await ready_order(client, a["customers"][0], a["restaurants"][0], drop=KITCHEN) for _ in range(3 if surge else 1)]


@pytest.mark.parametrize("surge", [False, True], ids=["normal", "surge"])
@pytest.mark.parametrize("km", [7.9, 8.1, 11.9, 12.1])
async def test_every_way_to_find_a_match_uses_the_same_radius(client, km, surge):
    """8 km, and 12 in a surge. A rider at 9 km was once good enough for a search, but overlooked when they came online."""
    a = await actors(client, riders=2, capacity=1)
    searcher, sleeper = a["riders"]
    orders = await orders_at_the_kitchen(client, a, surge)
    expected = km < (12 if surge else 8)

    # The rider is there already, and an order looks for one.
    await ping(client, searcher, KITCHEN[0] + km * KM, KITCHEN[1])
    result = await dispatch_order(uuid.UUID(orders[0]["id"]))
    assert result.surge["level"] == ("surge" if surge else "normal")
    assert bool(await open_offers(client, searcher)) == expected
    # What the monitoring says agrees.
    seen = (await client.get("/api/ops/orders", headers=auth(an_admin()))).json()["orders"]
    assert (km <= next(o["reach_km"] for o in seen if o["id"] == orders[0]["id"])) == expected

    # The orders looked in vain, and then a rider comes online there.
    await sql("DELETE FROM offers")
    await get_redis().flushdb()
    for order in orders:
        assert (await dispatch_order(uuid.UUID(order["id"]))).outcome == "no_rider"
    await ping(client, sleeper, KITCHEN[0] + km * KM, KITCHEN[1])
    assert await serve_riders_once() == 1
    assert bool(await open_offers(client, sleeper)) == expected


@pytest.mark.parametrize("km", [11.9, 12.1])
async def test_an_order_that_waited_in_a_surge_area_is_not_forgotten_for_a_new_one_next_door(client, km):
    a = await actors(client, riders=1, restaurants=2, capacity=1)
    cust, quiet, rider = a["customers"][0], a["restaurants"][1], a["riders"][0]
    waiting = await orders_at_the_kitchen(client, a, surge=True)
    await dispatch_order(uuid.UUID(waiting[0]["id"]))
    await sql("UPDATE orders SET ready_at = now() - interval '65 minutes'")  # 13 km worth of waiting
    there = (KITCHEN[0] + km * KM, KITCHEN[1])
    await put_restaurant_at(quiet, *there)
    await ping(client, rider, *there)
    new = await ready_order(client, cust, quiet, drop=there)
    result = await dispatch_order(uuid.UUID(new["id"]))
    (offer,) = await open_offers(client, rider)
    assert offer["order_id"] == (waiting[0]["id"] if km < 12 else new["id"])
    assert result.surge["level"] == ("surge" if km < 12 else "normal")  # of the order that got the rider


async def orders_left_waiting(client, a: dict, places: list[tuple[float, int]]) -> list[dict]:
    """Orders that nobody could take so far: (km north of the kitchen, minutes since the food was ready)."""
    orders = []
    for restaurant, (km, minutes) in zip(a["restaurants"], places, strict=True):
        there = (KITCHEN[0] + km * KM, KITCHEN[1])
        await put_restaurant_at(restaurant, *there)
        orders.append(await ready_order(client, a["customers"][0], restaurant, drop=there))
        assert (await dispatch_order(uuid.UUID(orders[-1]["id"]))).outcome == "no_rider"
        await sql("UPDATE orders SET ready_at = now() - make_interval(mins => :minutes) WHERE id = :id",
                  minutes=minutes, id=uuid.UUID(orders[-1]["id"]))  # fmt: skip
    return orders


async def test_riders_are_not_sent_across_the_city_past_food_that_is_waiting_next_to_them(client):
    """The oldest order once won from anywhere after a minute or two. In a rush that kept the riders on the road instead of
    delivering, and everybody waited longer: see scoring.py."""
    a = await actors(client, riders=1, restaurants=3, capacity=1)
    far, near, next_door = await orders_left_waiting(client, a, [(6.0, 10), (0.5, 5), (0.3, 0)])
    rider, got = a["riders"][0], []
    for _ in range(3):
        await ping(client, rider, *KITCHEN)
        await get_redis().zadd(keys.DISPATCH_RIDERS, {rider["id"]: time.time()})
        await serve_riders_once()
        (offer,) = await open_offers(client, rider)
        got.append(offer["order_id"])
        await sql("UPDATE orders SET status = 'CANCELLED' WHERE id = :id", id=uuid.UUID(offer["order_id"]))
        await sql("DELETE FROM offers")
    assert got == [near["id"], next_door["id"], far["id"]]  # five minutes count as 1 km, so 0.5 km and 5 minutes come first


async def test_a_new_order_gives_way_to_a_needier_one_but_not_to_one_that_is_only_older(client):
    a = await actors(client, riders=1, restaurants=3, capacity=1)
    older, needier = await orders_left_waiting(client, {**a, "restaurants": a["restaurants"][:2]}, [(5.0, 10), (0.6, 10)])
    rider, here = a["riders"][0], a["restaurants"][2]
    await put_restaurant_at(here, *KITCHEN)
    await ping(client, rider, *KITCHEN)
    await clear_queue()
    for expected, demand in ((needier, "busy"), (None, "normal")):
        new = await ready_order(client, a["customers"][0], here, drop=KITCHEN)
        assert (await dispatch_order(uuid.UUID(new["id"]))).surge["level"] == demand  # two orders for one rider, then one
        (offer,) = await open_offers(client, rider)
        assert offer["order_id"] == (expected or new)["id"] != older["id"]
        await sql("UPDATE orders SET status = 'CANCELLED' WHERE id <> :id", id=uuid.UUID(older["id"]))
        await sql("DELETE FROM offers")


async def test_a_new_order_steps_back_while_somebody_is_busy_with_the_needier_one(client):
    """It does not take that one's rider, and it does not wait for the lock either: it looks again in a moment."""
    a = await actors(client, riders=1, restaurants=2, capacity=1)
    (needier,) = await orders_left_waiting(client, {**a, "restaurants": a["restaurants"][:1]}, [(0.6, 10)])
    here = a["restaurants"][1]
    await put_restaurant_at(here, *KITCHEN)
    await ping(client, a["riders"][0], *KITCHEN)
    new = uuid.UUID((await ready_order(client, a["customers"][0], here, drop=KITCHEN))["id"])
    async with session_factory()() as busy, busy.begin():
        await busy.execute(text("SELECT 1 FROM orders WHERE id = :id FOR UPDATE"), {"id": uuid.UUID(needier["id"])})
        result = await asyncio.wait_for(dispatch_order(new), 5)
    assert (result.outcome, result.offer_id, result.retry_in) == ("gave_way", None, engine.STEP_BACK_SECONDS)
    assert await open_offers(client, a["riders"][0]) == []


async def test_however_many_old_orders_wait_far_away_the_one_next_door_is_seen(client, monkeypatch):
    """Only so many waiting orders are looked at for a rider. They were the oldest ones once: in a big rush all of them far away."""
    monkeypatch.setattr(engine, "LOOK_AT_ORDERS", 3)
    a = await actors(client, riders=1, restaurants=6, capacity=1)
    *_, near = await orders_left_waiting(client, a, [(5.0 + i / 10, 12) for i in range(5)] + [(0.2, 1)])
    rider = a["riders"][0]
    await ping(client, rider, *KITCHEN)
    assert await serve_riders_once() == 1
    assert [o["order_id"] for o in await open_offers(client, rider)] == [near["id"]]


async def test_and_of_too_many_the_one_that_waited_long_enough_is_seen(client, monkeypatch):
    """The same formula as scoring.rank, but in SQL, because there may be more orders than we can look at. Here: more than one."""
    monkeypatch.setattr(engine, "LOOK_AT_ORDERS", 1)
    a = await actors(client, riders=1, restaurants=2)
    far, near = await orders_left_waiting(client, a, [(3.0, 1), (1.0, 0)])
    rider = uuid.UUID(a["riders"][0]["id"])
    await ping(client, a["riders"][0], *KITCHEN)
    assert (await work_for(rider))[1] == [uuid.UUID(near["id"])]
    await sql("UPDATE orders SET ready_at = now() - interval '20 minutes' WHERE id = :id", id=uuid.UUID(far["id"]))  # four kilometres' worth
    assert (await work_for(rider))[1] == [uuid.UUID(far["id"])]


async def test_a_rider_whose_offer_is_withdrawn_is_free_for_others_at_once(client):
    a = await actors(client, riders=1, capacity=1)
    cust, rest, rider = a["customers"][0], a["restaurants"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    assert (await dispatch_order(uuid.UUID(order["id"]))).outcome == "offered"
    await get_redis().delete(keys.DISPATCH_RIDERS)
    assert (await set_status(client, order, rest, "CANCELLED")).status_code == 200
    assert await get_redis().zrange(keys.DISPATCH_RIDERS, 0, -1) == [rider["id"]] and await open_offers(client, rider) == []


# ---------- how long does it take?


async def test_every_stage_of_a_first_offer_is_measured(client, caplog):
    a = await actors(client, riders=2)
    rest, cust = a["restaurants"][0], a["customers"][0]
    for rider in a["riders"]:
        await ping(client, rider, rest["lat"], rest["lng"])
    await clear_queue()
    for _ in range(3):
        await ready_order(client, cust, rest)
    jobs = [job for _, job in await get_redis().xrange(keys.DISPATCH_STREAM)]
    jobs[2]["at"] = str(float(jobs[2]["at"]) - 5)  # this one lay on the queue for 5 s, and was READY before that
    await sql("UPDATE orders SET ready_at = ready_at - interval '6 seconds' WHERE id = :id", id=uuid.UUID(jobs[2]["order_id"]))
    for job in jobs:
        await run_job(job)
    speed = (await client.get("/api/ops/dispatch", headers=auth(an_admin()))).json()
    assert speed["first_offers"] == 3 and speed["queue"]["stream_length"] >= 0
    assert set(speed["stages_ms"]) == set(STAGES) - {"waited", "rider_job_age", "order_selection"} and all(speed["stages_ms"].values())
    slowest = {stage: values["max"] for stage, values in speed["stages_ms"].items()}
    assert slowest["in_queue"] >= 5000 and 900 < slowest["enqueue"] < 2000 and slowest["scoring"] < 1000
    assert speed["ready_to_first_offer_ms"]["p50"] < 1000 < speed["ready_to_first_offer_ms"]["max"]
    (slow,) = [r for r in caplog.records if r.getMessage() == "slow first offer"]  # and the log says where the time went
    assert slow.data["order_id"] == jobs[2]["order_id"] and slow.data["stages_ms"]["in_queue"] >= 5000
    assert (await client.get("/api/ops/dispatch", headers=auth(cust))).status_code == 403


async def test_a_first_offer_after_waiting_for_a_rider_says_what_it_waited_for(client, caplog):
    """A review found most "slow first offers" without a queue time: their offer came from a rider who freed up, and the
    wait for that rider looked like time lost by the server. Now each first offer says what started its search."""
    caplog.set_level(logging.INFO, logger="tomato.dispatch")
    a = await actors(client, riders=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await clear_queue()
    order = await ready_order(client, cust, rest)
    ((_, job),) = await get_redis().xrange(keys.DISPATCH_STREAM)
    await run_job(job)  # nobody is around
    await sql("UPDATE orders SET ready_at = ready_at - interval '20 seconds' WHERE id = :id", id=uuid.UUID(order["id"]))
    await ping(client, rider, rest["lat"], rest["lng"])  # comes online
    assert await serve_riders_once() == 1
    assert [o["order_id"] for o in await open_offers(client, rider)] == [order["id"]]
    speed = (await client.get("/api/ops/dispatch", headers=auth(an_admin()))).json()
    assert speed["first_offers"] == 1 and speed["found_at_once"] == 0 and speed["ready_to_first_offer_ms"] is None
    waited = speed["found_after_waiting"]["rider_free"]
    assert waited["orders"] == 1 and waited["waited_ms"]["max"] > 19_000 and waited["search_ms"]["max"] < 1000
    assert not [r for r in caplog.records if r.getMessage() == "slow first offer"]  # the server was not slow
    (logged,) = [r for r in caplog.records if r.getMessage() == "dispatch" and r.data["outcome"] == "offered"]
    assert logged.data["trigger"] == "rider_free" and logged.data["ms"]["waited"] > 19_000


# ---------- riders of the test hook


async def test_riders_from_the_hook_can_be_asked_before_their_first_ping(client):
    """They are created "near" a point. A test that relies on that gets an offer, and one that pings gets the rider it expects."""
    a = await actors(client, riders=3, online=True)
    cust, rest = a["customers"][0], a["restaurants"][0]
    status = (await client.get(f"/api/riders/{a['riders'][0]['id']}", headers=auth(a["riders"][0]))).json()
    assert status["status"] == "online" and status["location"]["lat"] == pytest.approx(a["riders"][0]["lat"])
    first = await ready_order(client, cust, rest)
    result = await dispatch_order(uuid.UUID(first["id"]))
    assert result.outcome == "offered"

    # Whoever pings goes before those who never did, even from further away (and beyond the first circle we search).
    pinged = next(r for r in a["riders"] if r["id"] != str(result.rider_id))
    await ping(client, pinged, rest["lat"] + 6 * KM, rest["lng"])
    await give(client, await ready_order(client, cust, rest), pinged)

    # Silent for a minute: offline, like everybody else.
    silent = [r["id"] for r in a["riders"] if r is not pinged]
    await get_redis().zadd(keys.RIDERS_SEEN, {rider_id: time.time() - 61 for rider_id in silent})
    assert sorted(await sweep_offline(get_redis())) == sorted(silent)
    assert await get_redis().scard(keys.RIDERS_AT_START) == 0


async def test_the_first_ping_of_a_rider_from_the_hook_counts_as_coming_online(client):
    a = await actors(client, riders=1, online=True)
    for woken in (1, 0):  # the second ping changes nothing
        await ping(client, a["riders"][0], 12.97, 77.59)
        assert await serve_riders_once() == woken


# ---------- an expired offer is expired everywhere


async def test_an_offer_past_its_deadline_is_gone_for_every_question_and_every_answer(client):
    """The sweeper closes expired offers twice a second. Until it does, the list, the rider's profile, ops, a decline and
    an accept must already agree that the offer is gone. A review found the profile counting it and a decline accepted."""
    a = await actors(client, riders=1)
    rider, rest = a["riders"][0], a["restaurants"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, a["customers"][0], rest)
    offer = await dispatch_order(uuid.UUID(order["id"]))
    await sql("UPDATE offers SET expires_at = now() - interval '1 second' WHERE id = :id", id=offer.offer_id)
    assert await open_offers(client, rider) == []
    assert (await client.get(f"/api/riders/{rider['id']}", headers=auth(rider))).json()["open_offers"] == 0
    assert (await client.get("/api/ops/overview", headers=auth(an_admin()))).json()["open_offers"] == 0
    seen = (await client.get("/api/ops/orders", headers=auth(an_admin()))).json()["orders"]
    assert [o["has_open_offer"] for o in seen] == [False]

    await clear_queue()
    r = await client.post(f"/api/riders/{rider['id']}/offers/{offer.offer_id}/decline", headers=auth(rider))
    assert r.status_code == 409 and r.json()["error"]["code"] == "OFFER_EXPIRED"
    async with session_factory()() as s:
        assert await s.scalar(select(Offer.status).where(Offer.id == offer.offer_id)) == "EXPIRED"
        assert await s.scalar(select(func.count()).select_from(OrderEvent).where(OrderEvent.type == "offer_declined")) == 0
    queued = [job for _, job in await get_redis().xrange(keys.DISPATCH_STREAM)]
    assert {"order_id": order["id"], "reason": "offer_expired"}.items() <= queued[0].items()  # and the order moves on
    again = await client.post(f"/api/riders/{rider['id']}/offers/{offer.offer_id}/decline", headers=auth(rider))
    assert again.json()["error"]["code"] == "OFFER_EXPIRED"
    assert (await accept(client, rider, offer.offer_id)).json()["error"]["code"] == "OFFER_EXPIRED"


async def test_a_decline_in_time_still_counts(client):
    a = await actors(client, riders=1)
    rider, rest = a["riders"][0], a["restaurants"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    offer = await dispatch_order(uuid.UUID((await ready_order(client, a["customers"][0], rest))["id"]))
    r = await client.post(f"/api/riders/{rider['id']}/offers/{offer.offer_id}/decline", headers=auth(rider))
    assert r.status_code == 200 and r.json()["status"] == "DECLINED"
    again = await client.post(f"/api/riders/{rider['id']}/offers/{offer.offer_id}/decline", headers=auth(rider))
    assert again.status_code == 409 and again.json()["error"]["code"] == "OFFER_NOT_AVAILABLE"


async def test_an_order_offered_a_moment_ago_by_another_worker_is_not_offered_again(client, monkeypatch):
    """Found by a load run: the check for an open offer inside the statement that locks a waiting order sees the database
    as it was when that statement began, and can miss an offer that another worker saved a moment later. The unique
    index refused the second offer (nothing unsafe happened), but the dispatch failed with an error. Here the check is
    blind on purpose, the way it is in that moment: the order must still get no second offer."""
    a = await actors(client, riders=2, capacity=1)
    (asked, free), rest, cust = a["riders"], a["restaurants"][0], a["customers"][0]
    await ping(client, asked, rest["lat"], rest["lng"])
    waiting = await ready_order(client, cust, rest)
    assert (await dispatch_order(uuid.UUID(waiting["id"]))).rider_id == uuid.UUID(asked["id"])
    await sql("UPDATE orders SET ready_at = now() - interval '3 minutes' WHERE id = :id", id=uuid.UUID(waiting["id"]))
    await ping(client, free, rest["lat"], rest["lng"])
    new = await ready_order(client, cust, rest)

    monkeypatch.setattr(engine, "_has_open_offer", lambda: false())  # blind, as in that moment
    result = await dispatch_order(uuid.UUID(new["id"]))
    assert result.outcome == "offered" and result.order_id == uuid.UUID(new["id"]) and result.rider_id == uuid.UUID(free["id"])
    async with session_factory()() as s:
        pending = (await s.execute(select(Offer.order_id).where(Offer.status == "PENDING"))).scalars().all()
    assert sorted(map(str, pending)) == sorted([waiting["id"], new["id"]])


async def test_somebody_who_only_refers_to_a_row_holds_up_nobody(client):
    """Whoever saves an offer or an event takes a light lock (KEY SHARE) on the order and the rider that it names. Our own locks
    (FOR NO KEY UPDATE) get along with it. FOR UPDATE would not: everything here would wait until the other one is done, and a
    search would take the order for busy."""

    async def meanwhile(what):
        async with session_factory()() as somebody, somebody.begin():
            for table in ("orders", "riders", "offers"):
                await somebody.execute(text(f"SELECT 1 FROM {table} FOR KEY SHARE"))
            return await asyncio.wait_for(what, 5)

    a = await actors(client, riders=1, restaurants=2, capacity=2)
    rider, (there, here), cust = a["riders"][0], a["restaurants"], a["customers"][0]
    (waiting,) = await orders_left_waiting(client, {**a, "restaurants": [there]}, [(0.1, 10)])
    await put_restaurant_at(here, *KITCHEN)
    await ping(client, rider, *KITCHEN)
    new, unpaid = await place(client, cust, here), await place(client, cust, here)
    assert (await meanwhile(pay(client, new))).status_code == 200
    assert (await meanwhile(set_status(client, new, here, "READY"))).status_code == 200

    result = await meanwhile(dispatch_order(uuid.UUID(new["id"])))
    assert (result.outcome, result.order_id) == ("gave_way", uuid.UUID(waiting["id"]))  # it has waited longer
    assert (await meanwhile(accept(client, rider, result.offer_id))).status_code == 200
    result = await meanwhile(dispatch_order(uuid.UUID(new["id"])))
    assert result.outcome == "offered"
    no = client.post(f"/api/riders/{rider['id']}/offers/{result.offer_id}/decline", headers=auth(rider))
    assert (await meanwhile(no)).status_code == 200

    await sql("UPDATE orders SET updated_at = now() - interval '1 hour' WHERE id = :id", id=uuid.UUID(unpaid["id"]))
    assert await meanwhile(cancel_unpaid()) == 1


# ---------- the slow lane: orders nobody can take


async def waiting_orders(client, a: dict, count: int) -> list[str]:
    """Orders that were searched for once, found nobody, and are due to be looked at again."""
    ids = [(await ready_order(client, a["customers"][0], a["restaurants"][0]))["id"] for _ in range(count)]
    for order_id in ids:
        await run_job({"order_id": order_id, "reason": "ready", "at": str(time.time())})
    await clear_queue()
    await make_due(ids)
    return ids


async def make_due(ids: list[str]) -> None:
    await get_redis().zadd(keys.DISPATCH_DELAYED, dict.fromkeys(ids, time.time() - 1))


async def attempts() -> set[int]:
    async with session_factory()() as s:
        return set(await s.scalars(select(Order.dispatch_attempts)))


async def test_orders_nobody_can_take_never_stand_in_front_of_a_new_one(client):
    """Found while testing on a small server: 600 orders left over from a test run were searched for again every 10 s,
    on the same queue as new orders and with a locked, written transaction each, and a new order waited 20 s for its
    first offer. Now they are looked at beside the queue, and finding nobody again writes nothing."""
    a = await actors(client, riders=1)
    ids = await waiting_orders(client, a, 5)
    assert await get_redis().xlen(keys.DISPATCH_STREAM) == 0
    assert await attempts() == {1}
    assert await retry_once() == 5
    assert await attempts() == {1}  # a glance, not a search
    assert await queue.planned(get_redis(), ids) == set(ids) and await queue.due_retries(get_redis()) == []  # all of them later


async def test_riders_of_somebody_elses_test_do_not_make_it_search(client):
    a = await actors(client, riders=1)
    ids = await waiting_orders(client, a, 2)
    for rider in (await actors(client, riders=3))["riders"]:  # another fleet, right there
        await ping(client, rider, a["restaurants"][0]["lat"], a["restaurants"][0]["lng"])
    assert await retry_once() == 2 and await attempts() == {1}
    assert await queue.planned(get_redis(), ids) == set(ids)


async def test_a_rider_who_rides_into_range_is_found_by_the_next_retry(client):
    """No event announces this: they were online all the time, only too far away."""
    a = await actors(client, riders=1)
    rider, rest = a["riders"][0], a["restaurants"][0]
    await ping(client, rider, rest["lat"] + 0.4, rest["lng"])  # 44 km away
    (order_id,) = await waiting_orders(client, a, 1)
    await retry_once()
    assert await open_offers(client, rider) == []
    await ping(client, rider, rest["lat"], rest["lng"])
    await make_due([order_id])
    await retry_once()
    assert [o["order_id"] for o in await open_offers(client, rider)] == [order_id]


@pytest.mark.parametrize(("km", "found"), [(7.5, True), (-7.5, True), (8.5, False)])
async def test_an_order_in_the_east_or_west_is_as_near_as_one_in_the_north(client, km, found):
    """A degree of longitude gets shorter to the north: 108 km in Bengaluru, and 98 in Delhi."""
    a = await actors(client, riders=1)
    rider, rest = a["riders"][0], a["restaurants"][0]
    there = offset_point(28.6, 77.2, abs(km), 90 if km > 0 else 270)
    await put_restaurant_at(rest, *there)
    order = await ready_order(client, a["customers"][0], rest, drop=there)
    assert (await dispatch_order(uuid.UUID(order["id"]))).outcome == "no_rider"
    await ping(client, rider, 28.6, 77.2)
    assert (await work_for(uuid.UUID(rider["id"])))[1] == ([uuid.UUID(order["id"])] if found else [])


async def test_nobody_looks_for_work_for_a_rider_who_is_not_there(client):
    a = await actors(client, riders=2)
    silent, unknown = (uuid.UUID(rider["id"]) for rider in a["riders"])
    rest = a["restaurants"][0]
    (order_id,) = await waiting_orders(client, a, 1)
    await ping(client, a["riders"][0], rest["lat"], rest["lng"])
    assert await work_for(silent) == (2, [uuid.UUID(order_id)])
    await get_redis().zadd(keys.RIDERS_SEEN, {str(silent): time.time() - 61})
    assert await work_for(silent) == (0, [])
    await get_redis().delete(keys.rider_location(unknown))  # as if they had never sent a position
    assert await work_for(unknown) == (0, [])


async def test_an_order_that_redis_has_forgotten_is_searched_for_all_the_same(client):
    """The glance works from what is cached. When in doubt it says: search."""
    a = await actors(client, riders=1)
    rider, rest = a["riders"][0], a["restaurants"][0]
    (order_id,) = await waiting_orders(client, a, 1)
    await ping(client, rider, rest["lat"], rest["lng"])
    await clear_queue()  # so that nobody but the next retry can bring them together
    await get_redis().delete(keys.order_track(order_id))
    await make_due([order_id])
    assert await retry_once() == 1
    assert [o["order_id"] for o in await open_offers(client, rider)] == [order_id]


async def test_a_cancelled_order_is_not_looked_at_for_ever(client):
    a = await actors(client, riders=1)
    (order_id,) = await waiting_orders(client, a, 1)
    assert (await set_status(client, {"id": order_id}, a["restaurants"][0], "CANCELLED")).status_code == 200
    await retry_once()
    assert await queue.planned(get_redis(), [order_id]) == set()


async def test_the_reconcile_loop_finds_lost_retries_and_leaves_planned_ones_alone(client):
    a = await actors(client, riders=1)
    planned, lost = await waiting_orders(client, a, 2)
    await get_redis().zrem(keys.DISPATCH_DELAYED, lost)  # a worker took it and died
    await sql("UPDATE orders SET last_dispatch_at = now() - interval '1 minute'")
    before = await get_redis().zscore(keys.DISPATCH_DELAYED, planned)
    assert await reconcile_once() == 1
    # It found nobody before, so it waits in the slow lane again, and not on the queue in front of new orders.
    assert await get_redis().zscore(keys.DISPATCH_DELAYED, lost) <= time.time() and await get_redis().xlen(keys.DISPATCH_STREAM) == 0
    assert await get_redis().zscore(keys.DISPATCH_DELAYED, planned) == before
    assert await reconcile_once() == 0  # once is enough
