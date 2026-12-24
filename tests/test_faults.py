"""The accidents of the start page (app/eval/faults.py): they happen as announced, and the everyday code deals with them."""

import time
import uuid

import pytest

from app.core import keys
from app.core.redis import get_redis
from app.dispatch.worker import presence_once, recover_once, run_job
from tests.helpers import actors, auth, open_offers, pay, ping, place, sql


async def cooking(client, riders: int = 1) -> tuple[dict, dict]:
    a = await actors(client, riders=riders)
    rest = a["restaurants"][0]
    for i, rider in enumerate(a["riders"]):
        await ping(client, rider, rest["lat"] + 0.002 * i, rest["lng"])
    order = await place(client, a["customers"][0], rest)
    await pay(client, order)
    return a, order


async def work_off_the_queue() -> int:
    jobs = [fields for _, fields in await get_redis().xrange(keys.DISPATCH_STREAM)]
    await get_redis().delete(keys.DISPATCH_STREAM)
    for job in jobs:
        await run_job(job)
    return len(jobs)


@pytest.mark.parametrize("accident", ["server", "worker"])
async def test_an_order_that_nobody_has_heard_of_is_found(client, accident):
    a, order = await cooking(client)
    assert (await client.post(f"/api/eval/break/{accident}/{order['id']}")).json()["on_the_queue"] is False
    seen = (await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))).json()
    assert seen["status"] == "READY"
    assert await work_off_the_queue() == 0 and await recover_once() == 0  # so far it could be just a moment's delay
    await sql("UPDATE orders SET ready_at = ready_at - interval '3 seconds'")
    if accident == "worker":
        assert await recover_once() == 0  # somebody seems to be looking at it
        await get_redis().zadd(keys.DISPATCH_WORKING, {order["id"]: time.time() - 11})
    assert await recover_once() == 1 and await work_off_the_queue() == 1
    assert [o["order_id"] for o in await open_offers(client, a["riders"][0])] == [order["id"]]


async def test_twenty_dispatchers_make_one_offer(client):
    a, order = await cooking(client, riders=5)
    result = (await client.post(f"/api/eval/break/dispatchers/{order['id']}")).json()
    assert result["offers_made"] == 1 and result["outcomes"]["offered"] == 1 and sum(result["outcomes"].values()) == 20
    assert [len(await open_offers(client, rider)) for rider in a["riders"]] == [1, 0, 0, 0, 0]


async def test_a_silent_phone_loses_the_offer_and_the_next_ping_brings_the_rider_back(client):
    a, order = await cooking(client, riders=2)
    near, next_one = a["riders"]
    await client.post(f"/api/eval/break/dispatchers/{order['id']}")
    assert len(await open_offers(client, near)) == 1
    assert (await client.post(f"/api/eval/break/phone/{near['id']}")).status_code == 200
    assert await presence_once() == [near["id"]]
    assert await work_off_the_queue() == 1
    assert (await open_offers(client, near), len(await open_offers(client, next_one))) == ([], 1)
    await client.post(f"/api/eval/break/phone/{near['id']}")  # again, while they are offline: nothing to break
    assert not await get_redis().zscore(keys.RIDERS_SEEN, near["id"])
    assert (await client.post(f"/api/eval/break/phone/{uuid.uuid4()}")).json()["error"]["code"] == "RIDER_NOT_FOUND"
    await ping(client, near, 12.97, 77.59)
    assert (await client.get(f"/api/riders/{near['id']}", headers=auth(near))).json()["status"] == "online"


async def test_only_test_orders_and_test_riders_can_be_broken(client):
    a, order = await cooking(client)
    await sql("UPDATE orders SET fleet = NULL")
    await sql("UPDATE riders SET fleet = NULL")
    for accident in ("server", "worker", "dispatchers"):
        assert (await client.post(f"/api/eval/break/{accident}/{order['id']}")).status_code == 404
    assert (await client.post(f"/api/eval/break/phone/{a['riders'][0]['id']}")).status_code == 404
    seen = (await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))).json()
    assert seen["status"] == "ACCEPTED"
    await sql("UPDATE orders SET fleet = 'a-test', status = 'DELIVERED' WHERE id = :id", id=uuid.UUID(order["id"]))
    assert (await client.post(f"/api/eval/break/server/{order['id']}")).json()["error"]["code"] == "NOT_COOKING"
