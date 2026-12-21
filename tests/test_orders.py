"""State machine, roles, idempotent creation and the error format."""

import asyncio
import uuid

from sqlalchemy import func, select

from app.core.config import settings
from app.core.db import session_factory
from app.models import Order
from tests.helpers import actors, auth, keyed, pay, place, set_status


async def test_order_json_has_id_status_total(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0], price=150)
    assert order["status"] == "PLACED" and order["total"] == 150.0 and uuid.UUID(order["id"])
    fetched = await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))
    assert fetched.status_code == 200 and fetched.json()["id"] == order["id"]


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
    for headers in ({}, {"Idempotency-Key": ""}, {"Idempotency-Key": "   "}, {"Idempotency-Key": "k" * 256}):
        r = await client.post("/api/orders", json=body, headers={**auth(cust), **headers})
        assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR", headers
        assert r.json()["error"]["details"][0]["field"].lower() == "idempotency-key"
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


async def test_order_list_filters_by_status_and_refuses_unknown_ones(client):
    a = await actors(client)
    cust = a["customers"][0]
    order = await place(client, cust, a["restaurants"][0])
    found = (await client.get("/api/orders?status=placed", headers=auth(cust))).json()["orders"]
    assert [o["id"] for o in found] == [order["id"]]
    assert (await client.get("/api/orders?status=DELIVERED", headers=auth(cust))).json()["orders"] == []
    wrong = await client.get("/api/orders?status=banana", headers=auth(cust))
    assert wrong.status_code == 422 and wrong.json()["error"]["code"] == "VALIDATION_ERROR"
