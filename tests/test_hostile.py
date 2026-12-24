"""Hostile callers: malformed and absurd input, somebody else's data, races between people, and abuse of what costs us
money or locks people out. Each test fails if the weakness it looks for is there; some of them once were."""

import asyncio
import json
import math
import time
import uuid

import pytest

from app.dispatch.engine import dispatch_order
from tests.helpers import (
    accept,
    actors,
    an_admin,
    auth,
    give,
    keyed,
    pay,
    ping,
    place,
    ready_order,
    send_webhook,
    set_status,
    webhook_body,
    with_a_claude_key,
)

DEEP = "[" * 200_000 + "]" * 200_000


@pytest.mark.parametrize("path", ["/api/orders", "/api/auth/login", "/api/auth/register", "/api/eval/actors", "/api/support/ask", "LOC"])
async def test_deeply_nested_json_is_a_400_not_a_crash(client, path):
    a = await actors(client, riders=1)
    rider = a["riders"][0]
    url = f"/api/riders/{rider['id']}/location" if path == "LOC" else path
    headers = {**keyed(a["customers"][0]), "Content-Type": "application/json"} if path != "LOC" else {**auth(rider), "Content-Type": "application/json"}
    r = await client.post(url, content=DEEP, headers=headers)
    assert r.status_code in (400, 422) and "error" in r.json(), (path, r.status_code, r.text[:200])


@pytest.mark.parametrize("body", ['{"lat": NaN, "lng": 77.5}', '{"lat": 12.9, "lng": Infinity}', '{"lat": 12.9, "lng": 77.5, "speed_kmh": NaN}',
                                  '{"lat": 12.9, "lng": 77.5, "heading": -Infinity}', '{"lat": "1e309", "lng": 77.5}'])
async def test_not_a_number_is_never_a_position(client, body):
    a = await actors(client, riders=1)
    rider = a["riders"][0]
    r = await client.post(f"/api/riders/{rider['id']}/location", content=body, headers={**auth(rider), "Content-Type": "application/json"})
    assert r.status_code == 422, (body, r.status_code, r.text[:300])


@pytest.mark.parametrize("item", ['{"name": "x", "price": NaN}', '{"name": "x", "price": Infinity}', '{"name": "x", "price": 10, "quantity": NaN}'])
async def test_not_a_number_is_never_a_price(client, item):
    a = await actors(client)
    raw = f'{{"restaurant_id": "{a["restaurants"][0]["id"]}", "items": [{item}]}}'
    r = await client.post("/api/orders", content=raw, headers={**keyed(a["customers"][0]), "Content-Type": "application/json"})
    assert r.status_code == 422, (item, r.status_code, r.text[:300])


@pytest.mark.parametrize("amount", ["NaN", "Infinity", '"NaN"', '"1e400"', "1e400", '"0x10"', "true", "null", '"100.000"'])
async def test_odd_payment_amounts_are_refused_or_exact(client, amount):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    raw = f'{{"id": "evt_{uuid.uuid4().hex}", "type": "payment.succeeded", "data": {{"order_id": "{order["id"]}", "amount": {amount}}}}}'.encode()
    r = await send_webhook(client, raw)
    if amount == '"100.000"':
        assert r.status_code == 200 and r.json()["payment_status"] == "PAID", r.text
    else:
        assert r.status_code == 400, (amount, r.status_code, r.text[:300])


async def test_nul_characters_are_refused_cleanly(client):
    a = await actors(client)
    cust = a["customers"][0]
    probes = [
        ("POST", "/api/auth/register", {}, {"role": "customer", "name": "A", "email": "a\u0000b@x.com", "password": "password123"}),
        ("POST", "/api/auth/login", {}, {"email": "a\u0000@x.com", "password": "x"}),
        ("POST", "/api/orders", keyed(cust), {"restaurant_id": a["restaurants"][0]["id"], "items": [{"name": "Dosa", "price": 1}], "notes": "a\u0000"}),
        ("POST", "/api/support/ask", auth(cust), {"question": "where\u0000"}),
    ]
    for method, url, headers, body in probes:
        r = await client.request(method, url, headers=headers, json=body)
        assert 400 <= r.status_code < 500 and "error" in r.json(), (url, r.status_code, r.text[:200])
    order = await place(client, cust, a["restaurants"][0])
    raw = json.dumps({"id": "evt_\u0000", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": order["total"]}}).encode()
    r = await send_webhook(client, raw)
    assert 400 <= r.status_code < 500, r.text


async def test_wrong_methods_and_paths_answer_in_our_shape(client):
    for method, url in (("PUT", "/api/orders"), ("DELETE", "/api/orders/x"), ("GET", "/api/nothing"), ("POST", "/api/orders/")):
        r = await client.request(method, url, json={})
        assert r.status_code in (307, 308) or "error" in r.json(), (method, url, r.status_code, r.text[:200])


async def test_customers_do_not_learn_who_was_asked_or_other_orders(client):
    a = await actors(client, riders=2, customers=2)
    (one, two), rest = a["riders"], a["restaurants"][0]
    mine, theirs = a["customers"]
    await ping(client, one, rest["lat"], rest["lng"])
    await ping(client, two, rest["lat"] + 0.002, rest["lng"])
    first = await ready_order(client, theirs, rest, drop=(rest["lat"] + 0.03, rest["lng"]))
    await give(client, first, one)
    order = await ready_order(client, mine, rest, drop=(rest["lat"] + 0.031, rest["lng"]))
    offer = await dispatch_order(uuid.UUID(order["id"]))
    asked = one if str(offer.rider_id) == one["id"] else two
    await client.post(f"/api/riders/{asked['id']}/offers/{offer.offer_id}/decline", headers=auth(asked))
    events = (await client.get(f"/api/orders/{order['id']}/events", headers=auth(mine))).json()["events"]
    shown = json.dumps(events)
    assert first["id"] not in shown, "another customer's order id"
    assert one["id"] not in shown and two["id"] not in shown, "ids of the riders who were asked"


async def test_a_failed_payment_after_a_good_one_changes_nothing(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    await pay(client, order)
    r = await send_webhook(client, webhook_body(order["id"], order["total"], kind="payment.failed"))
    seen = (await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))).json()
    assert r.status_code == 200 and seen["payment_status"] == "PAID" and seen["status"] == "ACCEPTED", (r.text, seen)


async def test_delivered_five_times_at_once_frees_the_rider_once(client):
    a = await actors(client, riders=1, capacity=2)
    rider, rest, cust = a["riders"][0], a["restaurants"][0], a["customers"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    orders = [await ready_order(client, cust, rest) for _ in range(2)]
    for order in orders:
        await give(client, order, rider)
        assert (await set_status(client, order, rider, "PICKED_UP")).status_code == 200
    answers = await asyncio.gather(*(set_status(client, orders[0], rider, "DELIVERED") for _ in range(5)))
    assert all(r.status_code == 200 for r in answers)
    me = (await client.get(f"/api/riders/{rider['id']}", headers=auth(rider))).json()
    assert me["active_orders"] == 1, me


async def test_cancel_racing_accept_leaves_the_books_straight(client):
    for _ in range(6):
        a = await actors(client, riders=1)
        rider, rest, cust = a["riders"][0], a["restaurants"][0], a["customers"][0]
        await ping(client, rider, rest["lat"], rest["lng"])
        order = await ready_order(client, cust, rest)
        offer = await dispatch_order(uuid.UUID(order["id"]))
        took, cancelled = await asyncio.gather(accept(client, rider, offer.offer_id), set_status(client, order, rest, "CANCELLED"))
        me = (await client.get(f"/api/riders/{rider['id']}", headers=auth(rider))).json()
        assert cancelled.status_code == 200 and me["active_orders"] == 0, (took.status_code, me)


async def test_payment_racing_cancel_owes_the_money_back(client):
    for _ in range(6):
        a = await actors(client)
        cust, rest = a["customers"][0], a["restaurants"][0]
        order = await place(client, cust, rest)
        paid, cancelled = await asyncio.gather(pay(client, order), set_status(client, order, cust, "CANCELLED"))
        seen = (await client.get(f"/api/orders/{order['id']}", headers=auth(cust))).json()
        if seen["status"] == "CANCELLED":
            assert seen["refund_due"] == order["total"] and seen["payment_status"] in ("REFUND_DUE",), seen
        else:
            assert cancelled.status_code == 200 or seen["status"] == "ACCEPTED", seen


async def test_take_back_racing_pickup_leaves_the_books_straight(client):
    for _ in range(6):
        a = await actors(client, riders=1)
        rider, rest, cust = a["riders"][0], a["restaurants"][0], a["customers"][0]
        await ping(client, rider, rest["lat"], rest["lng"])
        order = await ready_order(client, cust, rest)
        await give(client, order, rider)
        back, picked = await asyncio.gather(
            client.post(f"/api/ops/orders/{order['id']}/take-back", json={"rider_id": rider["id"]}, headers=auth(an_admin())), set_status(client, order, rider, "PICKED_UP")
        )
        seen = (await client.get(f"/api/orders/{order['id']}", headers=auth(an_admin()))).json()
        me = (await client.get(f"/api/riders/{rider['id']}", headers=auth(rider))).json()
        assert (seen["status"], me["active_orders"]) in (("PICKED_UP", 1), ("READY", 0)), (back.status_code, picked.status_code, seen["status"], me)


async def test_list_parameters_are_checked(client):
    a = await actors(client)
    for query in ("limit=-1", "limit=100000", "limit=abc", "status=EATEN"):
        r = await client.get(f"/api/orders?{query}", headers=auth(a["customers"][0]))
        assert r.status_code == 422 and "error" in r.json(), (query, r.status_code)


async def test_nobody_reaches_into_another_persons_things(client):
    mine = await actors(client, riders=1)
    other = await actors(client, riders=1)
    rider, rest, cust = mine["riders"][0], mine["restaurants"][0], mine["customers"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    await give(client, order, rider)
    before = (await client.get(f"/api/orders/{order['id']}", headers=auth(cust))).json()
    o, r = order["id"], rider["id"]
    attempts = [
        ("GET", f"/api/orders/{o}", None), ("GET", f"/api/orders/{o}/events", None), ("GET", f"/api/orders/{o}/track", None),
        ("POST", f"/api/orders/{o}/status", {"status": "CANCELLED"}), ("POST", f"/api/orders/{o}/status", {"status": "PICKED_UP"}),
        ("POST", "/api/support/ask", {"order_id": o, "question": "where?"}), ("POST", "/api/payments/mock/pay", {"order_id": o}),
        ("GET", f"/api/riders/{r}", None), ("GET", f"/api/riders/{r}/offers", None), ("GET", f"/api/riders/{r}/stream", None),
        ("POST", f"/api/riders/{r}/location", {"lat": 12.9, "lng": 77.5}),
        ("POST", f"/api/riders/{r}/offers/{uuid.uuid4()}/accept", None), ("POST", f"/api/riders/{r}/offers/{uuid.uuid4()}/decline", None),
        ("PUT", f"/api/restaurants/{rest['id']}/menu", {"items": [{"id": "a", "name": "A", "price": 1}]}),
        ("GET", "/api/ops/overview", None), ("POST", f"/api/ops/orders/{o}/take-back", None), ("GET", "/api/ops/delays", None),
    ]
    for who in (other["customers"][0], other["restaurants"][0], other["riders"][0]):
        for method, url, body in attempts:
            if url.endswith(("/track", "/stream")):
                async with client.stream(method, url, headers=auth(who)) as response:
                    status = response.status_code
            else:
                status = (await client.request(method, url, headers=auth(who), json=body)).status_code
            assert status in (403, 404), (who["id"][:8], method, url, status)
    after = (await client.get(f"/api/orders/{order['id']}", headers=auth(cust))).json()
    assert (after["status"], after["rider_id"]) == (before["status"], before["rider_id"]) == ("READY", rider["id"])


async def test_one_address_cannot_run_up_the_ai_bill(client, monkeypatch):
    """Anybody can make test customers, so a limit per customer alone does not cap what one address costs us."""
    from types import SimpleNamespace

    from app.core.config import settings
    from app.support import agent

    calls = []
    with_a_claude_key(monkeypatch)

    async def fake(messages):
        calls.append(1)
        return SimpleNamespace(stop_reason="refusal", content=[], model="m")

    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(agent, "_create", fake)
    a = await actors(client, customers=40)
    for cust in a["customers"]:
        await place(client, cust, a["restaurants"][0])
    began = time.perf_counter()
    answers = [await client.post("/api/support/ask", json={"question": "where is it?"}, headers=auth(cust)) for cust in a["customers"]]
    assert {r.status_code for r in answers} == {200}  # everybody gets an answer
    allowed = 30 + math.ceil((time.perf_counter() - began) / 2)  # 30 a minute: one more every two seconds
    assert 0 < len(calls) <= allowed, f"{len(calls)} paid AI calls from one address, and {allowed} are allowed"


async def test_wrong_passwords_from_one_place_do_not_lock_the_owner_out(client, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "client_ip_header", "X-Real-IP")
    account = {"role": "customer", "name": "Owner", "email": "owner@example.com", "password": "the-right-password"}
    assert (await client.post("/api/auth/register", json=account, headers={"X-Real-IP": "10.0.0.1"})).status_code == 201
    for i in range(15):
        await client.post("/api/auth/login", json={"email": account["email"], "password": f"guess-{i}"}, headers={"X-Real-IP": "6.6.6.6"})
    guessing = await client.post("/api/auth/login", json={"email": account["email"], "password": "guess-x"}, headers={"X-Real-IP": "6.6.6.6"})
    owner = await client.post("/api/auth/login", json={"email": account["email"], "password": account["password"]}, headers={"X-Real-IP": "10.0.0.1"})
    assert guessing.status_code == 429  # the guesser is slowed down
    assert owner.status_code == 200, owner.text  # the owner, elsewhere, is not
