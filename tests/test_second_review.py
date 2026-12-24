"""What a second reviewer found on 25 December, each first seen to fail. The common cause: a request or a message that arrives late,
or not at all, and something that nobody ever finishes."""

import uuid
from itertools import product

from sqlalchemy import text

from app.core import keys
from app.core.db import session_factory
from app.core.redis import get_redis
from app.dispatch.fleets import fits, works_with
from app.dispatch.worker import reconcile_once
from app.models import Rider
from tests.helpers import actors, an_admin, auth, give, pay, ping, place, ready_order, set_status, sql
from tests.test_privacy import two_riders


async def who_has(client, order: dict) -> str | None:
    return (await client.get(f"/api/orders/{order['id']}", headers=auth(an_admin()))).json()["rider_id"]


# ---------- taking an order back


async def test_a_late_repeat_does_not_take_the_order_from_the_next_rider(client):
    _, _, first, second, order = await two_riders(client)
    await give(client, order, first)
    path = f"/api/ops/orders/{order['id']}/take-back"
    by_name, by_key = {"json": {"rider_id": first["id"]}}, {"headers": auth(an_admin()) | {"Idempotency-Key": "release-first"}}
    assert (await client.post(path, **by_name, **by_key)).status_code == 200
    await give(client, order, second)
    for repeat in ({**by_name, "headers": auth(an_admin())}, by_key, {**by_name, **by_key}):
        r = await client.post(path, **repeat)
        assert r.status_code == 200 and r.json()["rider_id"] == second["id"], r.text
    assert (await client.get(f"/api/riders/{second['id']}", headers=auth(second))).json()["active_orders"] == 1
    events = (await client.get(f"/api/orders/{order['id']}/events", headers=auth(an_admin()))).json()["events"]
    assert sum(event["type"] == "rider_released" for event in events) == 1


async def test_an_order_is_always_taken_back_from_somebody_in_particular(client):
    _, _, first, second, order = await two_riders(client)
    await give(client, order, first)
    path, admin = f"/api/ops/orders/{order['id']}/take-back", auth(an_admin())
    nobody_named = await client.post(path, json={"reason": "?"}, headers=admin)
    assert (nobody_named.status_code, nobody_named.json()["error"]["code"]) == (400, "FROM_WHOM_REQUIRED")
    somebody_else = await client.post(path, json={"rider_id": second["id"]}, headers=admin)
    assert (somebody_else.status_code, somebody_else.json()["error"]["code"]) == (409, "NOT_THEIR_ORDER")
    assert await who_has(client, order) == first["id"]
    key = admin | {"Idempotency-Key": "k"}
    assert (await client.post(path, json={"rider_id": first["id"]}, headers=key)).status_code == 200
    await give(client, order, second)
    other_use = await client.post(path, json={"rider_id": second["id"]}, headers=key)
    assert (other_use.status_code, other_use.json()["error"]["code"]) == (409, "IDEMPOTENCY_KEY_REUSED")
    assert await who_has(client, order) == second["id"]


# ---------- who carries what, in Redis


async def finished(client) -> tuple[dict, dict, str]:
    _, _, rider, _, order = await two_riders(client)
    await give(client, order, rider)
    for status in ("PICKED_UP", "DELIVERED"):
        assert (await set_status(client, order, rider, status)).status_code == 200
    key = keys.rider_orders(rider["id"])
    await get_redis().sadd(key, order["id"])  # as if the message that it is finished had got lost
    return rider, order, key


async def test_the_worker_takes_a_finished_order_off_its_rider(client):
    _, order, key = await finished(client)
    await get_redis().delete(keys.order_track(order["id"]))
    await reconcile_once()
    assert not await get_redis().sismember(key, order["id"])


async def test_the_next_ping_clears_up_what_the_cache_has_forgotten(client):
    """Also long after the worker has looked at that order for the last time."""
    rider, order, key = await finished(client)
    redis = get_redis()
    await redis.delete(keys.order_track(order["id"]))
    nobody_knows = str(uuid.uuid4())
    await redis.sadd(key, nobody_knows)
    await ping(client, rider, 12.98, 77.59)  # looks both up
    await ping(client, rider, 12.98, 77.59)
    assert await redis.smembers(key) == set()


async def test_who_carries_what_is_not_kept_for_ever(client):
    rider, order, key = await finished(client)
    await ping(client, rider, 12.98, 77.59)
    await get_redis().sadd(key, order["id"])
    await ping(client, rider, 12.98, 77.59)
    assert await get_redis().ttl(key) != -1


# ---------- surge, for each test run


async def test_the_surge_view_says_what_dispatch_goes_by(client):
    """Two test runs at the same place: one has food for four and nobody to bring it, the other many riders and nothing to do."""
    here = {"near": {"lat": 12.97, "lng": 77.59}, "customers": 1, "restaurants": 1, "rider_capacity": 2, "details": True}
    busy = (await client.post("/api/eval/actors", json={**here, "riders": 1, "radius_km": 0.5})).json()
    await client.post("/api/eval/actors", json={**here, "riders": 12, "radius_km": 0.5})
    for _ in range(4):
        order = await place(client, busy["customers"][0], busy["restaurants"][0])
        await pay(client, order)
        await set_status(client, order, busy["restaurants"][0], "READY")
    seen = (await client.get("/api/ops/surge?lat=12.97&lng=77.59", headers=auth(an_admin()))).json()
    assert (seen["scope"], seen["level"], seen["demand"], seen["supply"]) == ("citywide", "normal", 4, 13)
    (run,) = seen["fleets"]
    assert (run["level"], run["demand"], run["supply"]) == ("surge", 4, 1)
    mine = (await client.get(f"/api/ops/orders?fleet={run['fleet']}", headers=auth(an_admin()))).json()["orders"]
    assert len(mine) == 4


async def test_both_ways_to_ask_who_works_with_whom_agree(client):
    fleets = [None, "1766512345000+", "1766512346000-aa", "1766512346000-bb", "1766512347000+", "1766512347000-cc"]
    async with session_factory()() as session:
        for mine, fleet in product(fleets, fleets):
            column = Rider.__table__.c.fleet
            sql_says = str(fits(column, fleet).compile(compile_kwargs={"literal_binds": True})).replace("riders.fleet", "x.fleet")
            row = await session.scalar(text(f"SELECT {sql_says} FROM (SELECT CAST(:mine AS varchar) AS fleet) x"), {"mine": mine})
            assert bool(row) == works_with(mine, fleet), (mine, fleet)


# ---------- finding one's own orders among hundreds


async def test_everybody_finds_their_own_order(client):
    a, b = await actors(client), await actors(client)
    mine = await place(client, a["customers"][0], a["restaurants"][0])
    others = [await place(client, b["customers"][0], b["restaurants"][0]) for _ in range(5)]
    admin, rest = auth(an_admin()), a["restaurants"][0]["id"]
    for path in ("/api/orders", "/api/ops/orders"):
        assert [o["id"] for o in (await client.get(f"{path}?restaurant_id={rest}", headers=admin)).json()["orders"]] == [mine["id"]]
        found, offset = [], 0
        while offset is not None:
            page = (await client.get(f"{path}?limit=2&offset={offset}", headers=admin)).json()
            found, offset = found + [o["id"] for o in page["orders"]], page["next_offset"]
        assert found == [o["id"] for o in reversed(others)] + [mine["id"]]
    delays = (await client.get(f"/api/ops/delays?include_on_time=true&restaurant_id={rest}", headers=admin)).json()
    assert [o["order_id"] for o in delays["orders"]] == [mine["id"]]
    stranger = await client.get(f"/api/orders?restaurant_id={rest}", headers=auth(b["customers"][0]))
    assert stranger.json()["orders"] == []  # a filter shows nobody more than they may see


async def test_test_orders_that_everybody_has_left_are_closed(client):
    a = await actors(client, riders=1)
    cust, rest, rider = a["customers"][0], a["restaurants"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    cooking = await place(client, cust, rest)
    await pay(client, cooking)
    on_the_road = await ready_order(client, cust, rest)
    await give(client, on_the_road, rider)
    await set_status(client, on_the_road, rider, "PICKED_UP")
    real = await place(client, cust, rest)
    await pay(client, real)
    fresh = await place(client, cust, rest)
    await sql("UPDATE orders SET updated_at = now() - interval '4 hours' WHERE id <> :id", id=uuid.UUID(fresh["id"]))
    await sql("UPDATE orders SET fleet = NULL WHERE id = :id", id=uuid.UUID(real["id"]))
    await reconcile_once()
    status = {name: (await client.get(f"/api/orders/{o['id']}", headers=auth(cust))).json()["status"]
              for name, o in (("cooking", cooking), ("road", on_the_road), ("real", real), ("fresh", fresh))}  # fmt: skip
    assert status == {"cooking": "CANCELLED", "road": "CANCELLED", "real": "ACCEPTED", "fresh": "PLACED"}
    assert (await client.get(f"/api/riders/{rider['id']}", headers=auth(rider))).json()["active_orders"] == 0
