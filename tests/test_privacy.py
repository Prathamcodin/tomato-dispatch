"""Who may see an order, and for how long the rider's position is anybody's business."""

import asyncio
import uuid

import pytest
from sqlalchemy import text

from app.core.db import session_factory
from app.core.redis import get_redis
from app.dispatch.engine import dispatch_order
from app.models import Order
from app.support.tools import SupportTools, load_context
from app.tracking.state import load_order_state, tracking_payload
from tests.helpers import accept, actors, an_admin, auth, give, keyed, pay, ping, put_restaurant_at, ready_order, set_status
from tests.test_tracking import events_of

HIDDEN = {"lat": 12.9999, "lng": 77.6111}  # where the rider goes once the order is none of their business


async def two_riders(client) -> tuple[dict, dict, dict, dict, dict]:
    a = await actors(client, riders=2)
    rest, cust, (near, far) = a["restaurants"][0], a["customers"][0], a["riders"]
    await put_restaurant_at(rest, 12.97, 77.59)
    await ping(client, near, 12.97, 77.59)
    await ping(client, far, 12.98, 77.59)
    return rest, cust, near, far, await ready_order(client, cust, rest)


async def codes(client, order: dict, who: dict) -> list[int]:
    out = []
    for path in ("", "/events", "/track"):
        r = await asyncio.wait_for(client.get(f"/api/orders/{order['id']}{path}", headers=auth(who)), timeout=5)
        out.append(r.status_code)
    return out


async def test_a_rider_with_an_open_offer_sees_only_what_they_need_to_decide(client):
    _, _, near, far, order = await two_riders(client)
    await dispatch_order(uuid.UUID(order["id"]))
    seen = await client.get(f"/api/orders/{order['id']}", headers=auth(near))
    assert seen.status_code == 200
    body = seen.json()
    assert body["pickup"] and body["dropoff"] and body["total"] == order["total"] and body["status"] == "READY"
    assert body["customer_id"] is None and body["notes"] is None and body["rider"] is None
    assert (await codes(client, order, near))[1:] == [403, 403]  # no timeline and no live tracking before accepting
    assert await codes(client, order, far) == [403, 403, 403]  # never asked


async def test_a_rider_is_seen_in_the_order_they_carry_and_not_in_the_one_before(client):
    """One list, one customer, one rider: where they are is shown with one order, and with the finished one no more."""
    a = await actors(client, riders=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    before, now = [await ready_order(client, cust, rest) for _ in range(2)]
    for order in (before, now):
        await give(client, order, rider)
        await set_status(client, order, rider, "PICKED_UP")
    await set_status(client, before, rider, "DELIVERED")
    listed = {o["id"]: o["rider"] for o in (await client.get("/api/orders", headers=auth(cust))).json()["orders"]}
    assert listed[now["id"]]["lat"] is not None and (listed[before["id"]]["lat"], listed[before["id"]]["lng"]) == (None, None)

    # And should somebody hand the position of a rider to a live event of a finished order: it is left out there too.
    where = {"id": rider["id"], "lat": 12.97, "lng": 77.59, "online": True}
    states = [await load_order_state(get_redis(), order["id"]) for order in (now, before)]
    assert [tracking_payload("snapshot", state, where)["rider"] is None for state in states] == [False, True]


async def test_only_ops_read_in_the_history_who_was_asked(client):
    _, cust, near, _, order = await two_riders(client)
    await dispatch_order(uuid.UUID(order["id"]))

    async def told(who: dict) -> dict:
        history = (await client.get(f"/api/orders/{order['id']}/events", headers=auth(who))).json()["events"]
        return next(event["data"] for event in history if event["type"] == "offer_created")

    ops, customer = await told(an_admin()), await told(cust)
    assert ops["rider_id"] == near["id"] and ops["distance_km"] == 0 and "score" in ops and "why" in ops
    assert not {"rider_id", "distance_km", "score", "why", "batch_with"} & set(customer)


@pytest.mark.parametrize("how", ["declined", "deadline_passed", "expired"])
async def test_a_rider_who_let_the_order_go_loses_access(client, how):
    _, _, near, far, order = await two_riders(client)
    offer = await dispatch_order(uuid.UUID(order["id"]))
    assert str(offer.rider_id) == near["id"]
    if how == "declined":
        assert (await client.post(f"/api/riders/{near['id']}/offers/{offer.offer_id}/decline", headers=auth(near))).status_code == 200
    else:  # "deadline_passed": 30 s are over but the sweeper has not closed the offer yet
        change = "expires_at = now() - interval '1 second'" + (", status = 'EXPIRED'" if how == "expired" else "")
        async with session_factory()() as s, s.begin():
            await s.execute(text(f"UPDATE offers SET {change} WHERE id = :id"), {"id": offer.offer_id})
    assert await codes(client, order, near) == [403, 403, 403]
    if how != "deadline_passed":
        await give(client, order, far)
        assert await codes(client, order, near) == [403, 403, 403]


async def test_taking_an_order_back_ends_the_first_riders_access_and_their_open_stream(client):
    _, _, near, _, order = await two_riders(client)
    await give(client, order, near)
    stream = asyncio.create_task(client.get(f"/api/orders/{order['id']}/track", headers=auth(near)))
    await asyncio.sleep(0.3)
    assert (await client.post(f"/api/ops/orders/{order['id']}/take-back", json={"rider_id": near["id"]}, headers=auth(an_admin()))).status_code == 200
    events = events_of((await asyncio.wait_for(stream, timeout=5)).text)
    assert all(e["rider"] is None or e["rider"]["id"] == near["id"] for e in events)
    assert await codes(client, order, near) == [403, 403, 403]


@pytest.mark.parametrize("ending", ["DELIVERED", "CANCELLED"])
async def test_the_riders_position_is_gone_once_the_order_is_finished(client, ending):
    rest, cust, near, _, order = await two_riders(client)
    await give(client, order, near)
    live = (await client.get(f"/api/orders/{order['id']}", headers=auth(cust))).json()
    assert live["rider"]["lat"] == pytest.approx(12.97)
    if ending == "DELIVERED":
        await set_status(client, order, near, "PICKED_UP")
    changed = await set_status(client, order, near if ending == "DELIVERED" else rest, ending)
    assert changed.status_code == 200 and changed.json()["rider"].get("lat") is None
    await ping(client, near, **HIDDEN)

    for who in (cust, rest, near):
        one = (await client.get(f"/api/orders/{order['id']}", headers=auth(who))).json()
        listed = (await client.get("/api/orders", headers=auth(who))).json()["orders"][0]
        for view in (one, listed):
            assert view["rider"]["id"] == near["id"]  # who it was stays on record; where they are does not
            assert view["rider"]["lat"] is None and view["rider"]["updated_at"] is None and view["rider"]["online"] is None
        fresh = await asyncio.wait_for(client.get(f"/api/orders/{order['id']}/track", headers=auth(who)), timeout=5)
        assert [e["status"] for e in events_of(fresh.text)] == [ending]
        assert events_of(fresh.text)[0]["rider"] is None and events_of(fresh.text)[0]["location"] is None
        assert "12.9999" not in fresh.text

    async with session_factory()() as s:
        ctx = await load_context(s, await s.get(Order, uuid.UUID(order["id"])))
    assert ctx.rider is None
    assert "km_to_customer" not in SupportTools(ctx).run("get_rider_location")


async def test_an_accepted_order_is_visible_to_its_rider(client):
    _, _, near, _, order = await two_riders(client)
    offer = await dispatch_order(uuid.UUID(order["id"]))
    accepted = await accept(client, near, offer.offer_id)
    assert accepted.json()["order"]["customer_id"] == order["customer_id"]
    full = await client.get(f"/api/orders/{order['id']}", headers=auth(near))
    assert full.status_code == 200 and full.json()["customer_id"] == order["customer_id"]


@pytest.mark.parametrize("ending", ["DELIVERED", "CANCELLED"])
async def test_a_rider_does_not_keep_the_customers_address(client, ending):
    a = await actors(client, riders=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    body = {"restaurant_id": rest["id"], "items": ["Dosa"], "notes": "Flat 4B, ring twice"}
    order = (await client.post("/api/orders", json=body, headers=keyed(cust))).json()
    await pay(client, order)
    await set_status(client, order, rest, "READY")
    await give(client, order, rider)

    async def seen_by(who: dict) -> list[dict]:
        one = await client.get(f"/api/orders/{order['id']}", headers=auth(who))
        many = await client.get("/api/orders", headers=auth(who))
        return [one.json(), many.json()["orders"][0]]

    for view in await seen_by(rider):  # on the job they need all of it
        assert view["dropoff"] == order["dropoff"] and view["customer_id"] == cust["id"] and view["notes"]
    if ending == "DELIVERED":
        await set_status(client, order, rider, "PICKED_UP")
    last = await set_status(client, order, rider if ending == "DELIVERED" else rest, ending)
    assert last.status_code == 200
    for view in await seen_by(rider) + ([last.json()] if ending == "DELIVERED" else []):
        assert (view["dropoff"], view["customer_id"], view["notes"]) == (None, None, None)
        assert view["id"] == order["id"] and view["status"] == ending and view["pickup"] and view["total"]  # their own history
    for view in await seen_by(cust) + await seen_by(rest) + await seen_by(an_admin()):
        assert view["dropoff"] == order["dropoff"] and view["customer_id"] == cust["id"]
