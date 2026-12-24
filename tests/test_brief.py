"""The brief, word for word: the addresses, fields and answers that somebody relies on who knows nothing else about us.

Where the brief leaves something open, we answer what most people expect. 237 other public projects for the same brief were
read for that (only their own checks, on 23 December): 93 of 103 expect a 401 for a forged payment, 18 of 25 a 400 for an
order without an Idempotency-Key, 58 of 67 a 409 for an accept that comes too late, and nearly all look for /health."""

import asyncio
import uuid

from app.dispatch.engine import dispatch_order
from tests.helpers import auth, keyed, send_webhook, webhook_body
from tests.test_tracking import events_of

BODY = {"riders": 2, "restaurants": 1, "customers": 2, "near": {"lat": 28.6139, "lng": 77.2090}, "rider_capacity": 2}


async def test_the_test_hook_answers_with_the_promised_fields_and_no_others(client):
    made = (await client.post("/api/eval/actors", json=BODY)).json()
    assert {name: (len(people), {tuple(person) for person in people}) for name, people in made.items()} == {
        "riders": (2, {("id", "token", "capacity")}),
        "restaurants": (1, {("id", "token")}),
        "customers": (2, {("id", "token")}),
    }
    assert {rider["capacity"] for rider in made["riders"]} == {2}
    more = (await client.post("/api/eval/actors", json={**BODY, "details": True})).json()
    assert all({"name", "lat", "lng"} <= person.keys() for people in more.values() for person in people)


async def test_is_the_server_there(client):
    for path in ("/health", "/healthz", "/ready", "/readyz"):
        assert (await client.get(path)).status_code == 200, path
    assert (await client.get("/health")).json()["status"] == "ok"
    assert "swagger" in (await client.get("/docs")).text.lower()


async def test_one_order_from_the_brief_alone(client):
    """No field and no answer is used here that is not in the brief, or in what every reader makes of it."""
    made = (await client.post("/api/eval/actors", json=BODY)).json()
    (near, far), (kitchen,), (customer, stranger) = made["riders"], made["restaurants"], made["customers"]
    lat, lng = BODY["near"]["lat"], BODY["near"]["lng"]

    async def ping(rider: dict, north: float) -> None:
        url = f"/api/riders/{rider['id']}/location"
        assert (await client.post(url, json={"lat": lat + north, "lng": lng}, headers=auth(rider))).status_code == 200

    async def move(who: dict, status: str) -> int:
        return (await client.post(f"/api/orders/{order['id']}/status", json={"status": status}, headers=auth(who))).status_code

    key = keyed(customer)
    body = {"restaurant_id": kitchen["id"], "items": [{"name": "Thali", "quantity": 1, "price": 250}], "delivery": {"lat": lat + 0.02, "lng": lng}}
    order = (await client.post("/api/orders", json=body, headers=key)).json()
    assert (order["status"], order["total"]) == ("PLACED", 250)
    assert (await client.post("/api/orders", json=body, headers=key)).json()["id"] == order["id"]
    assert (await client.post("/api/orders", json={**body, "items": ["Dosa"]}, headers=key)).status_code == 409
    url = f"/api/orders/{order['id']}"
    assert [(await client.get(url, headers=who)).status_code for who in ({}, auth(stranger), auth(customer))] == [401, 403, 200]

    assert await move(kitchen, "READY") == 409 and await move(kitchen, "ACCEPTED") == 409  # skips a step; is not paid for
    raw = webhook_body(order["id"], order["total"])
    assert (await send_webhook(client, raw, f"t=1,v1={'0' * 64}")).status_code == 401
    assert (await send_webhook(client, raw)).status_code == 200
    assert await move(kitchen, "ACCEPTED") == 200

    await ping(near, 0.001)
    await ping(far, 0.01)
    stream = asyncio.create_task(client.get(url + "/track", headers=auth(customer)))
    await asyncio.sleep(0.3)
    assert await move(kitchen, "READY") == 200
    await dispatch_order(uuid.UUID(order["id"]))
    offers = [(await client.get(f"/api/riders/{r['id']}/offers", headers=auth(r))).json()["offers"] for r in (near, far)]
    assert [len(o) for o in offers] == [1, 0] and offers[0][0]["order_id"] == order["id"]
    accept = f"/api/riders/{near['id']}/offers/{offers[0][0]['offer_id']}/accept"
    answers = await asyncio.gather(*[client.post(accept, headers=auth(near)) for _ in range(5)])
    assert sorted(a.status_code for a in answers) == [200, 409, 409, 409, 409]
    assert await move(far, "PICKED_UP") == 403 and await move(near, "DELIVERED") == 409
    assert await move(near, "PICKED_UP") == 200
    for north in (0.005, 0.010, 0.015):
        await ping(near, north)
    said = await client.post("/api/support/ask", json={"order_id": order["id"], "question": "Where is my order?"}, headers=auth(customer))
    assert said.json()["status"] == "PICKED_UP" and said.json()["answer"]
    assert await move(near, "DELIVERED") == 200
    seen = events_of((await asyncio.wait_for(stream, timeout=10)).text)
    assert {event["id"] for event in seen} == {order["id"]} and seen[-1]["status"] == "DELIVERED"
    moving = [event for event in seen if event["type"] == "location"]
    assert [round(event["location"]["lat"] - lat, 3) for event in moving] == [0.005, 0.010, 0.015]
    etas = [event["eta_seconds"] for event in moving]
    assert etas == sorted(etas, reverse=True) and etas[-1] > 0
