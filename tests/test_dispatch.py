"""Dispatch under concurrency (G1): the safety guarantees, tested with real races."""

import asyncio
import random
import time
import uuid

from sqlalchemy import delete, func, select, text, update

from app.core import keys
from app.core.config import settings
from app.core.db import session_factory
from app.core.redis import get_redis
from app.dispatch.engine import dispatch_order
from app.dispatch.worker import expire_offers, reassign_lost_riders, run_worker
from app.models import Offer, Order, OrderEvent, Restaurant, Rider
from app.riders.locations import sweep_offline
from tests.helpers import actors, auth, ping, ready_order, set_status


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
    # Two kitchens about 3.3 km apart: too far to count as one batched route.
    async with session_factory()() as s, s.begin():
        for i, rest in enumerate(a["restaurants"]):
            await s.execute(update(Restaurant).where(Restaurant.id == uuid.UUID(rest["id"])).values(lat=12.96 + 0.03 * i, lng=77.59))
    await ping(client, rider, 12.96, 77.59)

    for rest in a["restaurants"]:
        order = await ready_order(client, cust, rest)
        result = await dispatch_order(uuid.UUID(order["id"]))
        assert result.outcome == "offered", f"rider had a free slot but got {result.outcome}"
        r = await client.post(f"/api/riders/{rider['id']}/offers/{result.offer_id}/accept", headers=auth(rider))
        assert r.status_code == 200
    third = await ready_order(client, cust, a["restaurants"][0])
    assert (await dispatch_order(uuid.UUID(third["id"]))).outcome == "no_rider"


async def test_an_idle_rider_is_preferred_over_a_busy_one(client):
    a = await actors(client, riders=2, restaurants=2, capacity=2)
    cust = a["customers"][0]
    busy, idle = a["riders"]
    async with session_factory()() as s, s.begin():
        for i, rest in enumerate(a["restaurants"]):
            await s.execute(update(Restaurant).where(Restaurant.id == uuid.UUID(rest["id"])).values(lat=12.96 + 0.03 * i, lng=77.59))
    await ping(client, busy, 12.96, 77.59)
    first = await ready_order(client, cust, a["restaurants"][0])
    offer = await dispatch_order(uuid.UUID(first["id"]))
    await client.post(f"/api/riders/{busy['id']}/offers/{offer.offer_id}/accept", headers=auth(busy))

    # The busy rider is closer to the second kitchen, but someone idle is nearby.
    await ping(client, busy, 12.99, 77.59)
    await ping(client, idle, 13.00, 77.59)
    second = await ready_order(client, cust, a["restaurants"][1])
    assert str((await dispatch_order(uuid.UUID(second["id"]))).rider_id) == idle["id"]


async def test_dispatchers_competing_for_the_same_riders_do_not_deadlock(client):
    """More orders than riders, from kitchens that rank the riders in different orders: every
    dispatcher finds riders already taken and moves on to its next choice at the same time."""
    a = await actors(client, riders=8, restaurants=4, customers=4, capacity=1)
    corners = [(12.96, 77.58), (12.96, 77.60), (12.98, 77.58), (12.98, 77.60)]
    async with session_factory()() as s, s.begin():
        for rest, (lat, lng) in zip(a["restaurants"], corners, strict=True):
            await s.execute(update(Restaurant).where(Restaurant.id == uuid.UUID(rest["id"])).values(lat=lat, lng=lng))
    for i, rider in enumerate(a["riders"]):
        lat, lng = corners[i % 4]
        await ping(client, rider, lat + 0.001 * (i // 4), lng)
    orders = [await ready_order(client, a["customers"][i % 4], a["restaurants"][i % 4]) for i in range(24)]

    for _ in range(3):
        results = await asyncio.gather(*[dispatch_order(uuid.UUID(o["id"])) for o in orders], return_exceptions=True)
        errors = [r for r in results if isinstance(r, Exception)]
        assert not errors, f"{len(errors)} dispatches failed: {str(errors[0])[:200]}"
        async with session_factory()() as s, s.begin():
            pending = (await s.scalars(select(Offer.rider_id).where(Offer.status == "PENDING"))).all()
            assert len(pending) == len(set(pending)) == 8  # every rider busy once, nobody twice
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
            await asyncio.sleep(0.05)

    bots = [asyncio.create_task(rider_bot(r)) for r in riders]
    orders = [await ready_order(client, random.choice(custs), random.choice(rests)) for _ in range(30)]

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


async def test_silent_rider_keeps_the_order_unless_reassignment_is_switched_on(client, monkeypatch):
    a = await actors(client, riders=2)
    rest, cust = a["restaurants"][0], a["customers"][0]
    gone, backup = a["riders"]
    await ping(client, gone, rest["lat"], rest["lng"])
    await ping(client, backup, rest["lat"] + 0.01, rest["lng"])
    order = await ready_order(client, cust, rest)
    first = await dispatch_order(uuid.UUID(order["id"]))
    assert str(first.rider_id) == gone["id"]
    assert (await client.post(f"/api/riders/{gone['id']}/offers/{first.offer_id}/accept", headers=auth(gone))).status_code == 200

    # Their last ping was three minutes ago and they never picked the food up.
    await get_redis().hset(keys.rider_location(gone["id"]), "ts", time.time() - 180)
    assert await reassign_lost_riders() == []  # default: an accepted order never goes to a second rider
    monkeypatch.setattr(settings, "rider_reassign_after_seconds", 120)
    assert await reassign_lost_riders() == [uuid.UUID(order["id"])]
    now = (await client.get(f"/api/orders/{order['id']}", headers=auth(cust))).json()
    assert now["status"] == "READY" and now["rider_id"] is None
    assert (await client.get(f"/api/riders/{gone['id']}", headers=auth(gone))).json()["active_orders"] == 0

    second = await dispatch_order(uuid.UUID(order["id"]))
    assert str(second.rider_id) == backup["id"]
    assert (await client.post(f"/api/riders/{backup['id']}/offers/{second.offer_id}/accept", headers=auth(backup))).status_code == 200
    late = await set_status(client, order, gone, "PICKED_UP")
    assert late.status_code == 403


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
