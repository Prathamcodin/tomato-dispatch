"""The ETA of an order that nobody has yet learns from the last deliveries around there (app/tracking/usual.py)."""

import time
import uuid
from datetime import datetime

import pytest

from app.core.redis import get_redis, note_redis_failure
from app.tracking import usual
from app.tracking.usual import usual_extra_seconds
from tests.helpers import actors, auth, give, ping, place, put_restaurant_at, ready_order, set_status, sql

NORTH = 1 / 111.195  # a kilometre


async def deliver(client, a: dict, minutes: float) -> None:
    """A delivery that was at the door this long after the food was ready."""
    rider, rest = a["riders"][0], a["restaurants"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, a["customers"][0], rest, drop=(rest["lat"] + NORTH, rest["lng"]))
    await give(client, order, rider)
    assert (await set_status(client, order, rider, "PICKED_UP")).status_code == 200
    await sql("UPDATE orders SET ready_at = now() - make_interval(secs => :s) WHERE id = :id", s=minutes * 60, id=uuid.UUID(order["id"]))
    assert (await set_status(client, order, rider, "DELIVERED")).status_code == 200


async def eta_of_a_new_one(client, a: dict, restaurant: int = 0) -> dict:
    """One kilometre to go, and no rider is free (none has pinged from anywhere near)."""
    rest = a["restaurants"][restaurant]
    order = await ready_order(client, a["customers"][0], rest, drop=(rest["lat"] + NORTH, rest["lng"]))
    return order


RIDE_AND_HANDOVER = 1.3 / 20 * 3600 + 90  # a kilometre as the ETA counts it, and handing the food over


async def test_the_eta_learns_how_long_deliveries_really_take(client):
    a = await actors(client, riders=1, restaurants=2)
    await put_restaurant_at(a["restaurants"][0], 12.97, 77.59)
    await put_restaurant_at(a["restaurants"][1], 12.97, 77.72)  # 14 km further east
    for _ in range(4):
        await deliver(client, a, 30)
    # Four deliveries could be chance: still two minutes to find a rider.
    assert (await eta_of_a_new_one(client, a))["eta_seconds"] == pytest.approx(RIDE_AND_HANDOVER + 120, abs=2)
    await deliver(client, a, 30)
    late = await eta_of_a_new_one(client, a)
    assert late["eta_seconds"] == pytest.approx(30 * 60, abs=3)  # as the others: half an hour from ready to the door
    assert late["eta"]["stage"] == "finding_rider"
    # Somewhere else it is a quiet evening.
    assert (await eta_of_a_new_one(client, a, restaurant=1))["eta_seconds"] == pytest.approx(RIDE_AND_HANDOVER + 120, abs=2)
    # One flat tyre changes nothing.
    await deliver(client, a, 300)
    assert (await eta_of_a_new_one(client, a))["eta_seconds"] == pytest.approx(30 * 60, abs=3)


async def test_the_promise_is_honest_and_the_estimate_is_renewed_when_the_food_is_ready(client):
    a = await actors(client, riders=1)
    cust, rest = a["customers"][0], a["restaurants"][0]
    door = (rest["lat"] + NORTH, rest["lng"])

    def promised(order: dict) -> float:
        return (datetime.fromisoformat(order["promised_at"]) - datetime.fromisoformat(order["created_at"])).total_seconds()

    quiet = await place(client, cust, rest, drop=door)
    assert (await client.post("/api/payments/mock/pay", json={"order_id": quiet["id"]}, headers=auth(cust))).status_code == 200
    for _ in range(5):
        await deliver(client, a, 40)
    busy = await place(client, cust, rest, drop=door)
    extra = 40 * 60 - RIDE_AND_HANDOVER
    assert promised(busy) - promised(quiet) == pytest.approx(extra - 120, abs=3)  # better said before than excused afterwards
    # The first one was promised for a quiet evening, and that promise stays. But the ETA says how it is now.
    ready = (await set_status(client, quiet, rest, "READY")).json()
    assert promised(ready) == promised(quiet) and ready["eta_seconds"] == pytest.approx(40 * 60, abs=3)
    seen = (await client.get(f"/api/orders/{quiet['id']}", headers=auth(cust))).json()
    assert seen["eta_seconds"] == pytest.approx(40 * 60, abs=3)


async def test_only_the_last_deliveries_count_and_never_less_than_two_minutes(client):
    redis, here, now = get_redis(), (12.97, 77.59), time.time()
    key = usual._neighbourhood(None, *here)

    async def after(*deliveries: tuple[float, float]) -> int:
        """(minutes ago, extra minutes) of the deliveries we know about, the newest first."""
        await redis.delete(key)
        await redis.rpush(key, *(f"{now - ago * 60:.0f} {extra * 60:.0f}" for ago, extra in deliveries))
        return await usual_extra_seconds(redis, None, *here)

    assert await after(*[(5, 20)] * 5) == 20 * 60
    assert await after(*[(5, 20)] * 4, *[(50, 20)] * 20) == 120  # what was an hour ago says nothing about now
    assert await after(*[(5, -8)] * 10) == 120  # test riders who deliver in two seconds
    assert await after(*[(5, 600)] * 10) == 3600  # and nobody is told to wait ten hours
    assert await usual_extra_seconds(redis, "a-test-run", *here) == 120  # which is a world of its own


async def test_without_redis_nothing_is_known_and_everything_goes_on(client):
    a = await actors(client, riders=1)
    for _ in range(5):
        await deliver(client, a, 30)
    note_redis_failure()  # for the next seconds nobody waits for it
    order = await place(client, a["customers"][0], a["restaurants"][0])
    assert order["status"] == "PLACED" and order["eta"]["stage"] == "awaiting_confirmation"
    assert await usual_extra_seconds(get_redis(), None, 12.97, 77.59) == 120
