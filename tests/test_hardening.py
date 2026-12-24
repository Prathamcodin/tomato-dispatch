"""Edges found by outside reviews and by our own hunting: offline riders, coordinates that are almost a place, what the
dispatch numbers count, refunds, limits that hold across processes and without Redis. Each test failed before its fix."""

import asyncio
import time
import uuid

import pytest
from sqlalchemy import select

from app.core import keys
from app.core.db import session_factory
from app.core.redis import get_redis
from app.dispatch import worker
from app.dispatch.engine import dispatch_order
from app.models import Offer
from tests.helpers import accept, actors, an_admin, auth, keyed, open_offers, pay, ping, place, ready_order, set_status, sql


async def offer_status(offer_id) -> str:
    async with session_factory()() as s:
        return await s.scalar(select(Offer.status).where(Offer.id == offer_id))


async def test_an_offline_rider_cannot_accept(client):
    a = await actors(client, riders=1)
    rider, rest = a["riders"][0], a["restaurants"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    offer = await dispatch_order(uuid.UUID((await ready_order(client, a["customers"][0], rest))["id"]))
    await get_redis().zadd(keys.RIDERS_SEEN, {rider["id"]: time.time() - 120})  # silent for 2 minutes; not swept yet
    r = await client.post(f"/api/riders/{rider['id']}/offers/{offer.offer_id}/accept", headers=auth(rider))
    assert r.status_code == 409, r.text


async def test_a_rider_back_online_keeps_the_offer_made_after_coming_back(client, monkeypatch):
    a = await actors(client, riders=1)
    rider, rest, cust = a["riders"][0], a["restaurants"][0], a["customers"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    old = await dispatch_order(uuid.UUID((await ready_order(client, cust, rest))["id"]))
    await get_redis().zadd(keys.RIDERS_SEEN, {rider["id"]: time.time() - 120})
    real_sweep, new = worker.sweep_offline, {}

    async def sweep_then_comeback(redis):
        gone = await real_sweep(redis)
        # Between the sweep and the expiry: the rider pings again, and a new order is offered to them.
        await ping(client, rider, rest["lat"], rest["lng"])
        await sql("UPDATE offers SET status = 'EXPIRED' WHERE id = :id", id=old.offer_id)  # their old offer ran out anyway
        new["offer"] = await dispatch_order(uuid.UUID((await ready_order(client, cust, rest))["id"]))
        return gone

    monkeypatch.setattr(worker, "sweep_offline", sweep_then_comeback)
    await worker.presence_once()
    assert new["offer"].rider_id == uuid.UUID(rider["id"])
    assert await offer_status(new["offer"].offer_id) == "PENDING"


async def test_broken_coordinates_inside_the_delivery_are_refused(client):
    a = await actors(client)
    cases = [
        {"delivery": {"address": "MG Road", "location": {"lat": 12.98}}},
        {"delivery": {"lat": 12.98, "address": "MG Road"}},
        {"address": {"line1": "MG Road", "lng": 77.6}},
        {"delivery": {"coordinates": [12.98]}},
        {"delivery": {"location": [12.98, 77.6, 5]}},
        {"delivery": {"location": ["a", "b"]}},
        {"delivery": {"type": "Point", "coordinates": [77.6]}},
        {"delivery": {"geometry": {"type": "Point", "coordinates": "x"}}},
        {"delivery": {"address": "MG Road", "coords": "12.98"}},
    ]
    seen = {}
    for where in cases:
        body = {"restaurant_id": a["restaurants"][0]["id"], "items": [{"name": "Dosa", "price": 60}], **where}
        seen[str(where)] = (await client.post("/api/orders", json=body, headers=keyed(a["customers"][0]))).status_code
    assert set(seen.values()) == {422}, seen


async def test_a_first_offer_given_to_a_needier_order_is_measured(client):
    a = await actors(client, riders=1)
    rider, rest, cust = a["riders"][0], a["restaurants"][0], a["customers"][0]
    waiting = await ready_order(client, cust, rest)
    await dispatch_order(uuid.UUID(waiting["id"]))  # nobody around: it waits
    await sql("UPDATE orders SET ready_at = now() - interval '3 minutes' WHERE id = :id", id=uuid.UUID(waiting["id"]))
    await ping(client, rider, rest["lat"], rest["lng"])
    new = await ready_order(client, cust, rest)
    result = await dispatch_order(uuid.UUID(new["id"]))
    assert result.outcome == "gave_way" and result.order_id == uuid.UUID(waiting["id"])
    speed = (await client.get("/api/ops/dispatch", headers=auth(an_admin()))).json()
    assert speed["first_offers"] == 1, speed


async def test_a_rider_job_measures_its_own_age_and_the_order_choice(client):
    a = await actors(client, riders=1)
    rider, rest, cust = a["riders"][0], a["restaurants"][0], a["customers"][0]
    order = await ready_order(client, cust, rest)
    await dispatch_order(uuid.UUID(order["id"]))
    await ping(client, rider, rest["lat"], rest["lng"])
    await worker.find_work(uuid.UUID(rider["id"]), free_since=time.time() - 5)
    speed = (await client.get("/api/ops/dispatch", headers=auth(an_admin()))).json()
    found = speed["found_after_waiting"]["rider_free"]
    assert found["stages_ms"]["rider_job_age"]["max"] >= 4900 and found["stages_ms"]["order_selection"] is not None, found
    assert "in_queue" not in found["stages_ms"], found


async def test_dispatch_speed_covers_every_order(client):
    speed = (await client.get("/api/ops/dispatch", headers=auth(an_admin()))).json()
    assert "all_first_offers_ms" in speed and speed["ready_to_assigned_ms"] == {"orders": 0}, speed


async def test_the_time_until_a_rider_accepts_is_measured_apart_from_the_first_offer(client):
    a = await actors(client, riders=1)
    rider, rest, cust = a["riders"][0], a["restaurants"][0], a["customers"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    await dispatch_order(uuid.UUID(order["id"]))
    [offer] = await open_offers(client, rider)
    assert (await accept(client, rider, offer["offer_id"])).status_code == 200
    await sql("UPDATE orders SET ready_at = assigned_at - interval '7 seconds' WHERE id = :id", id=uuid.UUID(order["id"]))
    speed = (await client.get("/api/ops/dispatch", headers=auth(an_admin()))).json()
    assert speed["ready_to_assigned_ms"] == {"orders": 1, "p50": 7000, "p95": 7000, "p99": 7000, "max": 7000}, speed
    assert speed["all_first_offers_ms"]["max"] < 7000, speed


async def test_delay_reasons_say_whether_they_are_over(client):
    a = await actors(client, riders=1)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    await dispatch_order(uuid.UUID(order["id"]))
    body = (await client.post("/api/support/ask", json={"order_id": order["id"], "question": "why late?"}, headers=auth(a["customers"][0]))).json()
    assert all("resolved" in reason for reason in body["delay"]["reasons"]) and body["delay"]["reasons"], body["delay"]


async def test_every_refund_we_owe_is_counted_however_old(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    order = await place(client, cust, rest)
    await pay(client, order)
    await set_status(client, order, cust, "CANCELLED")
    await sql("UPDATE orders SET created_at = now() - interval '3 days', updated_at = now() - interval '3 days' WHERE id = :id", id=uuid.UUID(order["id"]))
    overview = (await client.get("/api/ops/overview", headers=auth(an_admin()))).json()
    assert overview["refunds_due"] == 1 and overview["refund_amount_due"] == order["total"], overview


async def test_limits_still_hold_while_redis_is_away(client, monkeypatch):
    from app.core import ratelimit
    from app.core.config import settings

    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(ratelimit, "redis_is_away", lambda: True)
    codes = []
    for i in range(25):
        r = await client.post("/api/auth/login", json={"email": "x@example.com", "password": f"guess{i}"})
        codes.append(r.status_code)
    assert 429 in codes, codes


@pytest.mark.parametrize("sixth_opens", ["on another process", "where the oldest is"])
async def test_the_stream_limit_holds_over_all_api_processes(client, sixth_opens):
    """Two hubs stand for two API processes. Six streams of one person on one order: the oldest closes, wherever it is."""
    from app.tracking.hub import RealtimeHub

    redis, person, channel = get_redis(), uuid.uuid4(), f"rt:order:{uuid.uuid4()}"
    first, second = RealtimeHub(), RealtimeHub()
    await first.start(redis)
    await second.start(redis)
    try:
        opened = []
        for hub in (first, first, first, second, second):
            queue = hub.subscribe(channel, person)
            await hub.claim(redis, channel, person, queue)
            opened.append(queue)
            await asyncio.sleep(0.02)  # the oldest goes first: they need different times, also by a clock with coarse ticks (Windows)
        assert all(q.empty() for q in opened)  # five are allowed
        there = second if sixth_opens == "on another process" else first
        newest = there.subscribe(channel, person)
        await there.claim(redis, channel, person, newest)
        for _ in range(50):
            if not opened[0].empty():
                break
            await asyncio.sleep(0.02)
        assert opened[0].get_nowait() is None and all(q.empty() for q in opened[1:] + [newest])
    finally:
        await first.stop()
        await second.stop()
