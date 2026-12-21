"""AI support: grounded answers through tool calls, the grounding guard, fallback, delay reasons."""

import uuid
from types import SimpleNamespace

from app.core.config import settings
from app.core.db import session_factory
from app.dispatch.engine import dispatch_order
from app.models import OrderEvent
from app.support import agent
from tests.helpers import actors, auth, ping, ready_order


def tool_call(name: str) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=f"toolu_{name}", name=name, input={})


def text_reply(text: str) -> SimpleNamespace:
    return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=text)], model="claude-opus-5-5")


class FakeClaude:
    """Stands in for the Messages API: replays a script and records what it was sent."""

    def __init__(self, *responses: SimpleNamespace) -> None:
        self.responses = list(responses)
        self.requests: list[list] = []

    async def __call__(self, messages: list) -> SimpleNamespace:
        self.requests.append(list(messages))
        return self.responses.pop(0)


async def picked_up_order(client) -> tuple[dict, dict, dict]:
    a = await actors(client, riders=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    offer = await dispatch_order(uuid.UUID(order["id"]))
    await client.post(f"/api/riders/{rider['id']}/offers/{offer.offer_id}/accept", headers=auth(rider))
    await client.post(f"/api/orders/{order['id']}/status", json={"status": "PICKED_UP"}, headers=auth(rider))
    await ping(client, rider, (rest["lat"] + cust["lat"]) / 2, (rest["lng"] + cust["lng"]) / 2)
    return order, cust, rider


async def test_claude_answers_from_tool_results(client, monkeypatch):
    order, cust, _ = await picked_up_order(client)
    fake = FakeClaude(
        SimpleNamespace(stop_reason="tool_use", content=[tool_call("get_order_status"), tool_call("get_rider_location")], model="m"),
        text_reply("Your rider has your food and is about 1 km away. It should reach you in about 5 minutes."),
    )
    monkeypatch.setattr(settings, "support_enabled", True)
    monkeypatch.setattr(agent, "_create", fake)

    r = await client.post("/api/support/ask", json={"order_id": order["id"], "question": "Where is my order?"}, headers=auth(cust))
    body = r.json()
    assert r.status_code == 200 and body["source"] == "claude"
    assert body["status"] == "PICKED_UP"
    assert body["tools_used"] == ["get_order_status", "get_rider_location"]
    tool_results = fake.requests[1][-1]["content"]
    assert '"status": "PICKED_UP"' in tool_results[0]["content"]  # the model saw the real status


async def test_reply_that_contradicts_the_database_is_replaced(client, monkeypatch):
    a = await actors(client)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    fake = FakeClaude(
        SimpleNamespace(stop_reason="tool_use", content=[tool_call("get_order_status")], model="m"),
        text_reply("Good news, your order has been delivered!"),
    )
    monkeypatch.setattr(settings, "support_enabled", True)
    monkeypatch.setattr(agent, "_create", fake)
    r = await client.post("/api/support/ask", json={"order_id": order["id"], "question": "where is it"}, headers=auth(a["customers"][0]))
    body = r.json()
    assert body["source"] == "fallback" and body["status"] == "READY"
    assert "delivered" not in body["answer"].lower()


async def test_answer_without_any_tool_call_is_not_trusted(client, monkeypatch):
    a = await actors(client)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    fake = FakeClaude(text_reply("It's on the way!"), text_reply("Really, it's on the way!"))
    monkeypatch.setattr(settings, "support_enabled", True)
    monkeypatch.setattr(agent, "_create", fake)
    r = await client.post("/api/support/ask", json={"order_id": order["id"], "question": "status?"}, headers=auth(a["customers"][0]))
    assert r.json()["source"] == "fallback"
    assert "Please look up the order" in fake.requests[1][-1]["content"]


async def test_fallback_is_grounded_when_claude_is_unavailable(client):
    order, cust, _ = await picked_up_order(client)
    r = await client.post("/api/support/ask", json={"question": "Where is my order?"}, headers=auth(cust))  # latest order
    body = r.json()
    assert r.status_code == 200 and body["source"] == "fallback" and body["order_id"] == order["id"]
    assert body["status"] == "PICKED_UP" and "km from you" in body["answer"] and body["eta_minutes"]


async def test_why_late_names_the_real_cause(client):
    a = await actors(client)
    cust = a["customers"][0]
    order = await ready_order(client, cust, a["restaurants"][0])
    async with session_factory()() as s, s.begin():
        for _ in range(2):
            s.add(OrderEvent(order_id=uuid.UUID(order["id"]), type="offer_expired", data={"reason": "timeout"}))
    r = await client.post("/api/support/ask", json={"order_id": order["id"], "question": "Why is it late?"}, headers=auth(cust))
    body = r.json()
    assert body["delay"]["primary"]["code"] == "RIDERS_NOT_ACCEPTING"
    assert "did not accept in time" in body["answer"]


async def test_cannot_ask_about_someone_elses_order(client):
    a = await actors(client, customers=2)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    r = await client.post("/api/support/ask", json={"order_id": order["id"], "question": "where?"}, headers=auth(a["customers"][1]))
    assert r.status_code == 403


async def test_ops_delay_view_classifies_late_orders(client):
    a = await actors(client, admins=1)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    async with session_factory()() as s, s.begin():
        s.add(OrderEvent(order_id=uuid.UUID(order["id"]), type="no_rider_available", data={"surge": {"level": "surge"}}))
    r = await client.get("/api/ops/delays?include_on_time=true", headers=auth(a["admins"][0]))
    body = r.json()
    assert r.status_code == 200 and body["count"] == 1
    codes = [x["code"] for x in body["orders"][0]["reasons"]]
    assert "NO_RIDER_NEARBY" in codes and "HIGH_DEMAND" in codes
    assert (await client.get("/api/ops/delays", headers=auth(a["customers"][0]))).status_code == 403


def test_status_contradiction_detector():
    assert agent.contradicts_status("Your order has been delivered.", "PICKED_UP")
    assert agent.contradicts_status("The rider has picked up your food", "READY")
    assert not agent.contradicts_status("Your order hasn't been picked up yet; the food is ready.", "READY")
    assert not agent.contradicts_status("It should be delivered in 10 minutes.", "PICKED_UP")
    assert not agent.contradicts_status("Your order has been delivered.", "DELIVERED")
