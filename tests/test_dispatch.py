"""Dispatch under concurrency (G1): the safety guarantees, tested with real races."""

import asyncio
import random
import time
import uuid

from sqlalchemy import delete, func, select, text, update

from app.core import keys
from app.core.db import session_factory
from app.core.redis import get_redis
from app.dispatch.engine import dispatch_order, retry_delay, work_for
from app.dispatch.worker import expire_offers, reconcile_once, run_job, run_worker
from app.models import Offer, Order, OrderEvent, Rider
from app.riders.locations import sweep_offline
from tests.helpers import (
    accept,
    actors,
    an_admin,
    auth,
    give,
    open_offers,
    ping,
    put_restaurant_at,
    ready_order,
    set_status,
    sql,
)


async def offers_for(order_id: str) -> list[Offer]:
    async with session_factory()() as s:
        return list((await s.scalars(select(Offer).where(Offer.order_id == uuid.UUID(order_id)))).all())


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
    orders = await asyncio.gather(*[ready_order(client, random.choice(custs), random.choice(rests)) for _ in range(30)])

    deadline = time.time() + 40
    while time.time() < deadline:
        async with session_factory()() as s:
            assigned = await s.scalar(select(func.count()).select_from(Order).where(Order.rider_id.is_not(None)))
        if assigned >= min(len(orders), len(riders) * 2):
            break
        await asyncio.sleep(0.2)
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
        return (await client.get("/api/ops/surge?lat=12.97&lng=77.59", headers=auth(an_admin()))).json()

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
    await sql("UPDATE orders SET ready_at = now() - interval '2 hours'")
    result = await dispatch_order(uuid.UUID(order["id"]))
    assert result.outcome == "no_rider" and result.retry_in == 120
    await sql("UPDATE orders SET last_dispatch_at = now() - interval '110 seconds'")
    assert await reconcile_once() == 0  # still waiting for its retry, not forgotten
    await sql("UPDATE orders SET last_dispatch_at = now() - interval '140 seconds'")
    assert await reconcile_once() == 1  # now it is
    # A rider who comes online gets it at once, whenever the next retry would have been.
    await get_redis().delete(keys.DISPATCH_STREAM)
    await ping(client, rider, rest["lat"], rest["lng"])
    jobs = [fields for _, fields in await get_redis().xrange(keys.DISPATCH_STREAM)]
    assert [(j.get("rider_id"), j["reason"]) for j in jobs] == [(rider["id"], "came_online")]
    await run_job(jobs[0])
    assert [o["order_id"] for o in await open_offers(client, rider)] == [order["id"]]
