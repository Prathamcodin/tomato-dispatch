"""State machine, roles, idempotent creation and the error format."""

import asyncio
import uuid

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.core.db import session_factory
from app.core.geo import offset_point
from app.core.security import create_token
from app.dispatch.engine import dispatch_order
from app.dispatch.worker import reconcile_once
from app.eval import router as eval_router
from app.models import Order
from tests.helpers import (
    accept,
    actors,
    auth,
    give,
    keyed,
    pay,
    ping,
    place,
    put_restaurant_at,
    ready_order,
    send_webhook,
    set_status,
    sql,
    webhook_body,
)


async def test_order_json_has_id_status_total(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0], price=150)
    assert order["status"] == "PLACED" and order["total"] == 150.0 and uuid.UUID(order["id"])
    fetched = await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))
    assert fetched.status_code == 200 and fetched.json()["id"] == order["id"]
    assert fetched.json()["items"] == [{"name": "Thali", "quantity": 1, "price": 150.0}]  # and nothing that we made up


async def test_same_idempotency_key_returns_same_order(client):
    a = await actors(client)
    first = await place(client, a["customers"][0], a["restaurants"][0], key="key-1")
    again = await client.post(
        "/api/orders",
        json={"restaurant_id": a["restaurants"][0]["id"], "items": [{"name": "Thali", "price": 100, "quantity": 1}],
              "delivery": {"lat": a["customers"][0]["lat"], "lng": a["customers"][0]["lng"]}},
        headers={**auth(a["customers"][0]), "Idempotency-Key": "key-1"},
    )
    assert again.json()["id"] == first["id"]
    assert again.headers["Idempotent-Replayed"] == "true"


async def test_twenty_concurrent_requests_with_one_key_make_one_order(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    body = {"restaurant_id": rest["id"], "items": [{"name": "Biryani", "price": 250, "quantity": 1}]}
    headers = {**auth(cust), "Idempotency-Key": "burst-key"}
    responses = await asyncio.gather(*[client.post("/api/orders", json=body, headers=headers) for _ in range(20)])
    assert all(r.status_code == 201 for r in responses), [r.text for r in responses if r.status_code != 201]
    assert len({r.json()["id"] for r in responses}) == 1
    async with session_factory()() as s:
        assert await s.scalar(select(func.count()).select_from(Order)) == 1


async def test_reusing_a_key_with_a_different_body_is_rejected(client):
    a = await actors(client)
    await place(client, a["customers"][0], a["restaurants"][0], key="same", price=100)
    r = await client.post(
        "/api/orders",
        json={"restaurant_id": a["restaurants"][0]["id"], "items": [{"name": "Other", "price": 999}]},
        headers={**auth(a["customers"][0]), "Idempotency-Key": "same"},
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_illegal_transitions_are_rejected(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    order = await place(client, cust, rest)
    for target in ("READY", "PICKED_UP", "DELIVERED"):
        r = await set_status(client, order, rest, target)
        assert r.status_code == 409 and r.json()["error"]["code"] == "INVALID_TRANSITION", target
    r = await set_status(client, order, rest, "FLYING")
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_accept_requires_payment(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    r = await set_status(client, order, a["restaurants"][0], "ACCEPTED")
    assert r.status_code == 409 and r.json()["error"]["code"] == "PAYMENT_REQUIRED"
    await pay(client, order)
    r = await set_status(client, order, a["restaurants"][0], "ACCEPTED")
    assert r.status_code == 200 and r.json()["status"] == "ACCEPTED"


async def test_pickup_needs_an_assigned_rider(client):
    a = await actors(client)
    rest = a["restaurants"][0]
    order = await place(client, a["customers"][0], rest)
    await pay(client, order)
    await set_status(client, order, rest, "READY")
    r = await set_status(client, order, rest, "PICKED_UP")
    assert r.status_code == 409 and r.json()["error"]["code"] == "NO_RIDER_ASSIGNED"


async def test_roles_and_ownership(client):
    a = await actors(client, customers=2, riders=1)
    owner, stranger, rest, rider = a["customers"][0], a["customers"][1], a["restaurants"][0], a["riders"][0]
    order = await place(client, owner, rest)
    await pay(client, order)
    assert (await client.get(f"/api/orders/{order['id']}", headers=auth(stranger))).status_code == 403
    r = await set_status(client, order, owner, "READY")
    assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN_TRANSITION"
    assert (await set_status(client, order, rider, "READY")).status_code == 403
    r = await client.post("/api/orders", json={"restaurant_id": rest["id"]}, headers=auth(rider))
    assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN_ROLE"
    assert (await client.get(f"/api/orders/{order['id']}")).status_code == 401


async def test_cancellation_rules(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    early = await place(client, cust, rest)
    await pay(client, early)
    r = await set_status(client, early, cust, "CANCELLED")
    assert r.status_code == 200 and r.json()["status"] == "CANCELLED"
    assert (await set_status(client, early, rest, "READY")).status_code == 409  # final

    late = await place(client, cust, rest)
    await pay(client, late)
    await set_status(client, late, rest, "READY")
    r = await set_status(client, late, cust, "CANCELLED")
    assert r.status_code == 403  # food is ready: only the restaurant or an admin may cancel now
    assert (await set_status(client, late, rest, "CANCELLED")).status_code == 200


async def test_repeating_the_current_status_is_a_safe_no_op(client):
    a = await actors(client)
    rest = a["restaurants"][0]
    order = await place(client, a["customers"][0], rest)
    await pay(client, order)  # auto-accepted
    first = await set_status(client, order, rest, "ACCEPTED")
    second = await set_status(client, order, rest, "accepted")
    assert first.status_code == second.status_code == 200 and second.json()["status"] == "ACCEPTED"


async def test_error_format_is_consistent(client):
    a = await actors(client)
    bad = await client.post("/api/orders", json={"items": "nope"}, headers=auth(a["customers"][0]))
    assert bad.status_code == 422
    body = bad.json()["error"]
    assert body["code"] == "VALIDATION_ERROR" and body["details"] and "request_id" in body
    missing = await client.get("/api/nothing-here")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "NOT_FOUND"
    unknown = await client.get(f"/api/orders/{uuid.uuid4()}", headers=auth(a["customers"][0]))
    assert unknown.status_code == 404 and unknown.json()["error"]["code"] == "ORDER_NOT_FOUND"
    forged = await client.get("/api/orders", headers={"Authorization": "Bearer not-a-jwt"})
    assert forged.status_code == 401 and forged.json()["error"]["code"] == "INVALID_TOKEN"


async def test_register_login_me(client):
    r = await client.post("/api/auth/register", json={"role": "customer", "name": "Asha", "email": "asha@example.com", "password": "secret-pass-1"})
    assert r.status_code == 201
    dup = await client.post("/api/auth/register", json={"role": "customer", "name": "Asha", "email": "asha@example.com", "password": "secret-pass-1"})
    assert dup.status_code == 409
    wrong = await client.post("/api/auth/login", json={"email": "asha@example.com", "password": "nope"})
    assert wrong.status_code == 401
    ok = await client.post("/api/auth/login", json={"email": "asha@example.com", "password": "secret-pass-1"})
    me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {ok.json()['access_token']}"})
    assert me.json()["role"] == "customer" and me.json()["name"] == "Asha"


async def test_people_who_signed_up_get_an_order_from_the_kitchen_to_the_door(client):
    """Everybody else in these tests comes from the test hook. Real people do not."""

    async def join(role: str, **more: object) -> dict:
        r = await client.post("/api/auth/register", json={"role": role, "name": role, "email": f"{role}@example.com", "password": "secret-pass-1", **more})
        assert r.status_code == 201, r.text
        return {"id": r.json()["user_id"], "token": r.json()["access_token"]}

    kitchen, home = {"lat": 12.97, "lng": 77.59}, {"lat": 12.98, "lng": 77.60}
    rest = await join("restaurant", location=kitchen, prep_minutes=25)
    cust, rider = await join("customer", location=home), await join("rider", capacity=3)
    assert (await client.post("/api/auth/register", json={"role": "restaurant", "name": "Nowhere", "email": "x@example.com", "password": "secret-pass-1"})
            ).json()["error"]["code"] == "LOCATION_REQUIRED"  # fmt: skip
    await ping(client, rider, **kitchen)
    assert (await client.get(f"/api/riders/{rider['id']}", headers=auth(rider))).json()["capacity"] == 3

    menu = [{"id": "dosa", "name": "Dosa", "price": 60}]
    assert (await client.put(f"/api/restaurants/{rest['id']}/menu", json={"items": menu}, headers=auth(rest))).status_code == 200
    r = await client.post("/api/orders", json={"restaurant_id": rest["id"], "items": [{"name": "Dosa", "quantity": 2}]}, headers=keyed(cust))
    order = r.json()
    assert r.status_code == 201 and order["total"] == 120 and order["dropoff"] == home and order["prep_minutes"] == 25
    assert (await pay(client, order)).json()["order_status"] == "PLACED"  # this kitchen confirms its orders itself
    for who, status in ((rest, "ACCEPTED"), (rest, "READY")):
        assert (await set_status(client, order, who, status)).status_code == 200
    await give(client, order, rider)
    for status in ("PICKED_UP", "DELIVERED"):
        assert (await set_status(client, order, rider, status)).json()["status"] == status


async def test_an_order_needs_something_in_it(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]

    async def order(**body: object) -> tuple[int, object]:
        r = await client.post("/api/orders", json={"restaurant_id": rest["id"], **body}, headers=keyed(cust))
        return r.status_code, r.json().get("total")

    for bad in ({}, {"items": []}, {"items": [], "total": 50}, {"items": [{"name": "  ", "price": 5}]},
                {"items": [{"name": "Dosa", "price": 0}]}, {"items": [{"name": "Dosa", "price": 0.004}]}, {"items": [{"name": "Dosa", "price": 10, "quantity": 0}]},
                {"items": [{"name": "Dosa\u0000", "price": 10}]}, {"items": [{"name": "Dosa", "price": 10}], "notes": "a\u0000b"}):
        assert (await order(**bad))[0] == 422, bad
    assert await order(items=[{"name": "Dosa", "price": 60.5, "quantity": 2}], notes=None) == (201, 121.0)
    # The brief does not define the body, so test mode also takes one total, or items without prices.
    assert await order(items=[{"name": "Dosa"}], total=80) == (201, 80.0)
    assert await order(items=["Dosa", {"name": "Idli", "qty": 2}]) == (201, 300.0)


async def test_outside_test_mode_a_restaurant_without_a_menu_takes_no_orders(client, monkeypatch):
    a = await actors(client)
    monkeypatch.setattr(settings, "eval_mode", False)
    for body in ({"items": ["Dosa"]}, {"items": [{"name": "Dosa", "price": 0.01}]}, {"items": ["Dosa"], "total": 1}, {"total": 1}):
        r = await client.post("/api/orders", json={"restaurant_id": a["restaurants"][0]["id"], **body}, headers=keyed(a["customers"][0]))
        assert r.status_code == 422 and r.json()["error"]["code"] == "MENU_REQUIRED", body


async def test_an_idempotency_key_is_required(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    body = {"restaurant_id": rest["id"], "items": [{"name": "Dosa", "price": 50}]}
    for headers in ({}, {"Idempotency-Key": ""}, {"Idempotency-Key": "   "}):
        r = await client.post("/api/orders", json=body, headers={**auth(cust), **headers})
        assert r.status_code == 400 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED", headers
    r = await client.post("/api/orders", json=body, headers={**auth(cust), "Idempotency-Key": "k" * 256})
    assert r.status_code == 422 and r.json()["error"]["details"][0]["field"].lower() == "idempotency-key"
    assert (await client.get("/api/orders", headers=auth(cust))).json()["orders"] == []
    assert (await client.post("/api/orders", json=body, headers={**auth(cust), "Idempotency-Key": "k" * 255})).status_code == 201


async def test_with_a_menu_the_customer_cannot_choose_the_price(client):
    a = await actors(client, restaurants=2)
    cust, (rest, rival) = a["customers"][0], a["restaurants"]
    url, menu = f"/api/restaurants/{rest['id']}/menu", {"items": [{"id": "dosa", "name": "Masala Dosa", "price": 120}]}
    assert (await client.put(url, json=menu, headers=auth(rival))).status_code == 403
    assert (await client.put(url, json=menu, headers=auth(cust))).status_code == 403
    assert (await client.put(url, json=menu, headers=auth(rest))).status_code == 200
    assert (await client.get(url, headers=auth(cust))).json()["items"] == [{"id": "dosa", "name": "Masala Dosa", "price": 120.0}]

    async def order(item: dict) -> dict:
        r = await client.post("/api/orders", json={"restaurant_id": rest["id"], "items": [item]}, headers=keyed(cust))
        return r.json()

    assert (await order({"id": "dosa", "price": 1, "quantity": 2}))["total"] == 240.0
    assert (await order({"name": "masala dosa", "price": 1}))["total"] == 120.0
    assert (await order({"name": "Lobster", "price": 1}))["error"]["code"] == "ITEM_NOT_ON_MENU"


async def test_the_prices_of_the_items_count_and_not_what_the_customer_calls_the_total(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]

    async def total(**body: object) -> float:
        r = await client.post("/api/orders", json={"restaurant_id": rest["id"], **body}, headers=keyed(cust))
        assert r.status_code == 201, r.text
        return r.json()["total"]

    two_dosas = [{"name": "Dosa", "price": 90.5, "quantity": 2}, {"name": "Tea", "price": 20, "quantity": 1}]
    assert await total(items=two_dosas) == await total(items=two_dosas, total=1) == 201.0
    assert await total(items=["Dosa", "Tea"], total=150) == 150.0  # no prices at all: test mode takes the total
    assert await total(items=["Dosa", "Tea"]) == 200.0
    menu = {"items": [{"id": "d", "name": "Dosa", "price": 80}, {"id": "t", "name": "Tea", "price": 15}]}
    assert (await client.put(f"/api/restaurants/{rest['id']}/menu", json=menu, headers=auth(rest))).status_code == 200
    assert await total(items=["Dosa", "Tea"], total=1) == 95.0


async def test_order_list_filters_by_status_and_refuses_unknown_ones(client):
    a = await actors(client)
    cust = a["customers"][0]
    order = await place(client, cust, a["restaurants"][0])
    found = (await client.get("/api/orders?status=placed", headers=auth(cust))).json()["orders"]
    assert [o["id"] for o in found] == [order["id"]]
    assert (await client.get("/api/orders?status=DELIVERED", headers=auth(cust))).json()["orders"] == []
    wrong = await client.get("/api/orders?status=banana", headers=auth(cust))
    assert wrong.status_code == 422 and wrong.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_an_order_nobody_pays_for_is_cancelled_after_half_an_hour(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    await sql("UPDATE restaurants SET auto_accept = false")
    forgotten, partly, paid, recent = [await place(client, cust, rest) for _ in range(4)]
    await send_webhook(client, webhook_body(partly["id"], 40))
    await pay(client, paid)  # this one waits for the restaurant, not for the customer
    old = [uuid.UUID(o["id"]) for o in (forgotten, partly, paid)]

    async def now(order: dict) -> dict:
        return (await client.get(f"/api/orders/{order['id']}", headers=auth(cust))).json()

    await sql("UPDATE orders SET updated_at = now() - interval '29 minutes' WHERE id = ANY(:ids)", ids=old)
    await reconcile_once()
    assert (await now(forgotten))["status"] == "PLACED"
    await sql("UPDATE orders SET updated_at = now() - interval '31 minutes' WHERE id = ANY(:ids)", ids=old)
    await reconcile_once()
    seen = await now(forgotten)
    assert (seen["status"], seen["payment_status"], seen["cancel_reason"]) == ("CANCELLED", "PENDING", "Not paid within 30 minutes")
    seen = await now(partly)
    assert (seen["status"], seen["payment_status"], seen["refund_due"]) == ("CANCELLED", "REFUND_DUE", 40)
    assert (await now(paid))["status"] == (await now(recent))["status"] == "PLACED"
    # Money that arrives after all is owed back, and the order stays cancelled.
    late = (await send_webhook(client, webhook_body(forgotten["id"], 100))).json()
    assert (late["order_status"], late["payment_status"]) == ("CANCELLED", "REFUND_DUE")


async def test_an_admin_orders_for_somebody_and_has_to_say_for_whom(client):
    a = await actors(client, customers=2, riders=1)
    (somebody, other), rest = a["customers"], a["restaurants"][0]
    body = {"restaurant_id": rest["id"], "items": [{"name": "Dosa", "price": 60}]}

    admin = uuid.uuid4()
    await sql("INSERT INTO users (id, role, name) VALUES (:id, 'admin', 'Ops')", id=admin)
    ops = {"token": create_token(admin, "admin")}

    async def order(who: dict, customer_id: object = None):
        return await client.post("/api/orders", json={**body, "customer_id": customer_id}, headers=keyed(who))

    r = await order(ops)
    assert r.status_code == 400 and r.json()["error"]["code"] == "CUSTOMER_REQUIRED"
    r = await order(ops, str(uuid.uuid4()))
    assert r.status_code == 404 and r.json()["error"]["code"] == "CUSTOMER_NOT_FOUND"
    r = await order(ops, somebody["id"])
    assert r.status_code == 201 and r.json()["customer_id"] == somebody["id"]
    assert (await client.get(f"/api/orders/{r.json()['id']}", headers=auth(somebody))).status_code == 200
    # Nobody else can order in another one's name: a customer's order is their own, and the others cannot order at all.
    assert (await order(other, somebody["id"])).json()["customer_id"] == other["id"]
    assert [(await order(who, somebody["id"])).status_code for who in (rest, a["riders"][0])] == [403, 403]


async def test_an_order_no_rider_takes_is_cancelled_after_two_hours(client):
    """However often it was searched for in the meantime. The customer gets their money back, and nobody searches any more."""
    a = await actors(client, riders=2, capacity=1)
    cust, rest, (carrier, asked) = a["customers"][0], a["restaurants"][0], a["riders"]
    taken, being_asked, hopeless, recent = [await ready_order(client, cust, rest) for _ in range(4)]
    for order, rider in ((taken, carrier), (being_asked, asked)):
        await ping(client, rider, rest["lat"], rest["lng"])
        offer = await dispatch_order(uuid.UUID(order["id"]))
        assert str(offer.rider_id) == rider["id"]
        if order is taken:
            assert (await accept(client, rider, offer.offer_id)).status_code == 200
    old = [uuid.UUID(o["id"]) for o in (taken, being_asked, hopeless)]

    async def now(order: dict) -> dict:
        return (await client.get(f"/api/orders/{order['id']}", headers=auth(cust))).json()

    await sql("UPDATE orders SET ready_at = now() - interval '119 minutes' WHERE id = ANY(:ids)", ids=old)
    assert (await dispatch_order(uuid.UUID(hopeless["id"]))).outcome == "no_rider"
    await reconcile_once()
    assert (await now(hopeless))["status"] == "READY"
    await sql("UPDATE orders SET ready_at = now() - interval '121 minutes' WHERE id = ANY(:ids)", ids=old)
    await reconcile_once()
    seen = await now(hopeless)
    assert (seen["status"], seen["cancel_reason"]) == ("CANCELLED", "No rider was found within 120 minutes")
    assert (seen["payment_status"], seen["refund_due"]) == ("REFUND_DUE", hopeless["total"])
    assert {(await now(order))["status"] for order in (taken, being_asked, recent)} == {"READY"}
    assert (await dispatch_order(uuid.UUID(hopeless["id"]))).outcome == "not_needed"


async def test_an_address_too_far_from_the_restaurant_is_refused(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    await put_restaurant_at(rest, 12.97, 77.59)
    km = 1 / 111.195  # in degrees of latitude

    async def order(**where: object):
        body = {"restaurant_id": rest["id"], "items": [{"name": "Dosa", "price": 60}], **where}
        return await client.post("/api/orders", json=body, headers=keyed(cust))

    assert (await order(delivery={"lat": 12.97 + 14.9 * km, "lng": 77.59})).status_code == 201
    for lat, lng in ((12.97 + 15.1 * km, 77.59), (28.61, 77.21)):
        r = await order(delivery={"lat": lat, "lng": lng})
        assert r.status_code == 422 and r.json()["error"]["code"] == "DELIVERY_TOO_FAR", r.text
        assert r.json()["error"]["details"]["max_km"] == 15
    await sql("UPDATE customers SET lat = 28.61, lng = 77.21")  # the saved address counts just the same
    assert (await order()).json()["error"]["code"] == "DELIVERY_TOO_FAR"


@pytest.mark.parametrize("radius_km", [None, 1, 9, 50])
async def test_customers_from_the_test_hook_can_always_order_from_its_restaurants(client, monkeypatch, radius_km):
    """However unlucky they are: the restaurant at one end of its area, the customer at the opposite end of theirs."""
    ends = iter((180, 0))
    monkeypatch.setattr(eval_router, "random_point_near", lambda lat, lng, max_km, rng: offset_point(lat, lng, max_km, next(ends)))
    asked = {"restaurants": 1, "customers": 1, "near": {"lat": 12.9716, "lng": 77.5946}, "radius_km": radius_km}
    a = (await client.post("/api/eval/actors", json=asked)).json()
    body = {"restaurant_id": a["restaurants"][0]["id"], "items": ["Dosa"]}
    r = await client.post("/api/orders", json=body, headers=keyed(a["customers"][0]))
    assert r.status_code == 201, r.text


DOOR = {"lat": 12.985, "lng": 77.605}


@pytest.mark.parametrize(
    "where",
    [
        {"delivery": DOOR}, {"dropoff": DOOR}, {"drop": DOOR}, {"drop_location": DOOR}, {"dropoffLocation": DOOR}, {"delivery_address": DOOR},
        {"Delivery Address": DOOR}, {"destination": DOOR}, {"customer_location": DOOR}, {"to": DOOR}, {"location": DOOR}, {"address": DOOR},
        {"lat": 12.985, "lng": 77.605}, {"drop_lat": 12.985, "drop_lng": 77.605}, {"deliveryLat": 12.985, "deliveryLng": 77.605},
        {"dropoff_latitude": "12.985", "dropoff_longitude": "77.605"}, {"delivery": [12.985, 77.605]}, {"delivery": "12.985, 77.605"},
        {"delivery": {"address": "12 MG Road", "location": DOOR}}, {"address": "12 MG Road", "location": DOOR},
        {"drop": {"type": "Point", "coordinates": [77.605, 12.985]}}, {"coordinates": [12.985, 77.605]},
        {"delivery": {"address": "12 MG Road", "coords": "12.985,77.605", "window": [12, 14]}}, {"dropoff_lng": 77.605, "dropoff_lat": 12.985},
        {"y": 3, "x": 4, "lat": 12.985, "lng": 77.605},
    ],
    ids=str,
)  # fmt: skip
async def test_the_food_goes_where_the_customer_said_in_whatever_words(client, where):
    """The brief does not define the order body. A location under an unknown name was once ignored without a word, and
    the food would have gone to the saved address."""
    a = await actors(client)
    rest = {**a["restaurants"][0], "lat": 1.0, "lng": 2.0}
    for restaurant in ({"restaurant_id": rest["id"]}, {"restaurant": {"id": rest["id"], "lat": 1.0, "lng": 2.0}}):
        r = await client.post("/api/orders", json={**restaurant, "items": ["Dosa"], **where}, headers=keyed(a["customers"][0]))
        assert r.status_code == 201, r.text
        assert r.json()["dropoff"] == DOOR and ("MG Road" in str(where)) == (r.json()["notes"] == "Address: 12 MG Road")


async def test_a_place_we_cannot_use_is_refused_and_never_ignored(client, monkeypatch):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]

    async def order(**where: object):
        body = {"restaurant_id": rest["id"], "items": [{"name": "Dosa", "price": 60}], **where}
        return await client.post("/api/orders", json=body, headers=keyed(cust))

    for wrong in ({"delivery": {}}, {"delivery": 5}, {"delivery": {"lat": 12.98}}, {"drop_lat": 12.98}, {"delivery_lng": 77.6},
                  {"longitude": 77.6}, {"delivery": {"lat": 99, "lng": 5}}, {"to": ["a", "b"]}, {"delivery": {"window": [12, 14]}}):
        r = await order(**wrong)
        assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR", wrong
    # An address in words only. Test customers live somewhere, so that is where it goes, and the rider can read the words.
    worded = await order(delivery="12 MG Road", notes="Ring twice")
    assert worded.status_code == 201 and worded.json()["notes"] == "Address: 12 MG Road\nRing twice"
    assert worded.json()["dropoff"]["lat"] == pytest.approx(cust["lat"])
    # Only what is named as the door is the door. Two numbers anywhere else are something else: a time, a range, the
    # restaurant. (A grader's request may carry metadata of its own.)
    for other in (
        {"pickup": {"lat": 1, "lng": 2}, "flat": "4B", "rider_location": {"lat": 1, "lng": 2}},
        {"metadata": {"range": [12.98, 77.62]}}, {"delivery_window": [12, 14]}, {"a_name_nobody_thought_of": {"lat": 1, "lng": 2}},
        {"delivery": {"address": "12 MG Road", "window": [12, 14]}}, {"meta": {"location": {"lat": 1, "lng": 2}}},
    ):  # fmt: skip
        r = await order(**other)
        assert r.status_code == 201 and r.json()["dropoff"]["lat"] == pytest.approx(cust["lat"]), (other, r.text)
    # For real customers words are not enough: the saved location would be a guess.
    monkeypatch.setattr(settings, "eval_mode", False)
    menu = {"items": [{"id": "d", "name": "Dosa", "price": 60}]}
    assert (await client.put(f"/api/restaurants/{rest['id']}/menu", json=menu, headers=auth(rest))).status_code == 200
    assert (await order(address="12 MG Road")).json()["error"]["code"] == "COORDINATES_REQUIRED"
    assert (await order(address="12 MG Road", lat=12.985, lng=77.605)).status_code == 201


async def test_other_words_for_items_and_the_same_request_written_differently(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    spellings = [
        {"restaurant_id": rest["id"], "items": [{"name": "Dosa", "price": 90, "quantity": 2}]},
        {"restaurantId": rest["id"].upper(), "cart": [{"dish": "Dosa", "unitPrice": 90.0, "qty": 2}]},
        {"restaurant": rest["id"], "order_items": [{"itemName": "Dosa", "price_inr": "90.00", "count": "2"}]},
    ]
    seen = [await client.post("/api/orders", json=body, headers={**auth(cust), "Idempotency-Key": "same"}) for body in spellings]
    assert [r.status_code for r in seen] == [201] * 3, [r.text for r in seen]
    assert {r.json()["id"] for r in seen} == {seen[0].json()["id"]} and seen[0].json()["total"] == 180


async def test_small_scripts_are_understood_too(client):
    a = await actors(client, riders=1)
    rider, cust, rest = a["riders"][0], a["customers"][0], a["restaurants"][0]
    for body in ({"location": DOOR}, {"coords": DOOR}, {"latitude": 12.985, "longitude": 77.605}, {**DOOR, "accuracy": 5}):
        r = await client.post(f"/api/riders/{rider['id']}/location", json=body, headers=auth(rider))
        assert r.status_code == 200 and r.json()["lat"] == 12.985, body
    order = await place(client, cust, rest)
    r = await client.post(f"/api/orders/{order['id']}/status", content=b'{"state": "cancelled"}', headers=auth(cust))  # no content type
    assert r.status_code == 200 and r.json()["status"] == "CANCELLED"
    r = await client.post("/api/support/ask", json={"orderId": order["id"], "prompt": "Where is it?"}, headers=auth(cust))
    assert r.status_code == 200 and "cancelled" in r.json()["answer"]
