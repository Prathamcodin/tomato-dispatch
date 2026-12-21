"""AI support: tool-grounded answers, the checks that keep invented facts out, the fallback, delay reasons."""

import json
import uuid
from types import SimpleNamespace

import anthropic
import httpx2  # what the Anthropic SDK uses
import pytest

from app.core.config import settings
from app.core.db import session_factory
from app.models import OrderEvent
from app.support import agent
from app.support.grounding import Facts, numbers_in, problems
from tests.helpers import actors, an_admin, auth, give, pay, ping, place, ready_order, set_status


def tool_calls(*names: str) -> SimpleNamespace:
    blocks = [SimpleNamespace(type="tool_use", id=f"toolu_{name}", name=name, input={}) for name in names]
    return SimpleNamespace(stop_reason="tool_use", content=blocks, model="claude-opus-5-5")


def says(text: str) -> SimpleNamespace:
    return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text=text)], model="claude-opus-5-5")


ALL_TOOLS = tool_calls("get_order_status", "get_rider_location", "get_eta", "get_delay_analysis")


class FakeClaude:
    """Stands in for the Messages API: replays a script and records what it was sent."""

    def __init__(self, *responses: SimpleNamespace) -> None:
        self.responses = list(responses)
        self.requests: list[list] = []

    async def __call__(self, messages: list) -> SimpleNamespace:
        self.requests.append(list(messages))
        return self.responses.pop(0)


@pytest.fixture
def claude(monkeypatch):
    async def content_judge(facts: dict, reply: str) -> SimpleNamespace:
        return says(json.dumps({"unsupported": [], "supported": True}))

    def script(*responses: SimpleNamespace) -> FakeClaude:
        fake = FakeClaude(*responses)
        monkeypatch.setattr(settings, "support_enabled", True)
        monkeypatch.setattr(agent, "_create", fake)
        monkeypatch.setattr(agent, "_create_judgement", content_judge)
        return fake

    return script


async def ask(client, customer: dict, question: str, order: dict | None = None) -> dict:
    body = {"question": question, **({"order_id": order["id"]} if order else {})}
    r = await client.post("/api/support/ask", json=body, headers=auth(customer))
    assert r.status_code == 200, r.text
    return r.json()


async def picked_up_order(client) -> tuple[dict, dict]:
    a = await actors(client, riders=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest, drop=(rest["lat"] + 0.03, rest["lng"]))
    await give(client, order, rider)
    await set_status(client, order, rider, "PICKED_UP")
    await ping(client, rider, rest["lat"] + 0.01, rest["lng"])
    return order, cust


def answer(eta: int, **changes: object) -> SimpleNamespace:
    truth = {"status": "PICKED_UP", "rider_assigned": True, "eta_minutes": eta, "is_late": False, "reason_codes": [],
             "reply": f"Your rider has your food and should reach you in about {eta} minutes."}
    return says(json.dumps(truth | changes))


async def test_a_correct_answer_reaches_the_customer(client, claude):
    order, cust = await picked_up_order(client)
    eta = (await ask(client, cust, "where?", order))["eta_minutes"]
    fake = claude(ALL_TOOLS, answer(eta))
    body = await ask(client, cust, "Where is my order?", order)
    assert body["source"] == "claude" and body["status"] == "PICKED_UP" and f"{eta} minutes" in body["answer"]
    assert body["tools_used"][:2] == ["get_order_status", "get_rider_location"]
    assert '"status": "PICKED_UP"' in fake.requests[1][-1]["content"][0]["content"]  # it saw the real data


async def test_any_wrong_fact_throws_the_answer_away(client, claude):
    order, cust = await picked_up_order(client)
    eta = (await ask(client, cust, "where?", order))["eta_minutes"]
    wrong = [
        {"status": "DELIVERED"},
        {"rider_assigned": False},
        {"eta_minutes": eta + 7},
        {"is_late": True},
        {"reason_codes": ["SLOW_TRAFFIC"]},
        {"reply": f"Your rider will be there in {eta + 7} minutes."},
        {"reply": "  "},
    ]
    for change in wrong:
        claude(ALL_TOOLS, answer(eta, **change))
        body = await ask(client, cust, "Where is my order?", order)
        assert body["source"] == "fallback" and body["status"] == "PICKED_UP", change
        assert "km from you" in body["answer"]


async def test_an_answer_without_looking_or_without_structure_is_not_used(client, claude):
    order, cust = await picked_up_order(client)
    fake = claude(answer(5), answer(5))
    assert (await ask(client, cust, "status?", order))["source"] == "fallback"
    assert "look up the order" in fake.requests[1][-1]["content"]
    cut_off = SimpleNamespace(stop_reason="max_tokens", content=[SimpleNamespace(type="text", text='{"status": "PI')], model="m")
    refused = SimpleNamespace(stop_reason="refusal", content=[], model="m")
    for last in (says("It's on the way!"), says("[1, 2]"), says('{"status": "PICKED_UP"}'), cut_off, refused):
        claude(ALL_TOOLS, last)
        assert (await ask(client, cust, "status?", order))["source"] == "fallback"


async def test_wording_the_judge_does_not_support_is_not_shown(client, claude, monkeypatch):
    order, cust = await picked_up_order(client)
    eta = (await ask(client, cust, "where?", order))["eta_minutes"]
    untrue = f"Your rider fell off the bike but should reach you in about {eta} minutes."

    async def unreachable(*_):
        raise anthropic.APIConnectionError(request=None)

    async def says_no(facts: dict, reply: str) -> SimpleNamespace:
        assert reply == untrue and facts["get_order_status"]["status"] == "PICKED_UP"
        return says(json.dumps({"unsupported": ["Your rider fell off the bike"], "supported": False}))

    for judgement in (says_no, unreachable):  # an answer that could not be checked is not shown either
        claude(ALL_TOOLS, answer(eta, reply=untrue))
        monkeypatch.setattr(agent, "_create_judgement", judgement)
        assert (await ask(client, cust, "Where is my order?", order))["source"] == "fallback"


def test_every_number_must_come_from_the_data():
    result = {"km_to_customer": 1.23, "evidence": "Usual prep time is 15 min; this one took 25 min", "now": "2026-12-21T09:42:10+00:00", "late": True}
    known = numbers_in(result)
    assert known == {1.23, 15.0, 25.0}
    facts = Facts("PICKED_UP", True, None, False, frozenset(), frozenset(known))

    def wrong(reply: str) -> bool:
        truth = {"status": "PICKED_UP", "rider_assigned": True, "eta_minutes": None, "is_late": False, "reason_codes": []}
        return bool(problems({**truth, "reply": reply}, facts))

    for fine in ("About 1.2 km away.", "Roughly 1 km.", "Prep took 25 minutes instead of fifteen.", "Nearly there!"):
        assert not wrong(fine), fine
    for invented in ("About 3 km away.", "It took 42 minutes.", "Five more minutes.", "Arriving at 9:42."):
        assert wrong(invented), invented


async def test_the_request_we_send_is_one_the_sdk_and_the_documented_api_accept(client, monkeypatch):
    """The real SDK, with only the network replaced: catches a misspelled or misplaced parameter."""
    sent: list[dict] = []

    def api(request: httpx2.Request) -> httpx2.Response:
        sent.append({"headers": request.headers, **json.loads(request.content)})
        blocks = [{"type": "tool_use", "id": f"toolu_{t}", "name": t, "input": {}} for t in ("get_order_status", "get_eta")]
        facts = {"status": "READY", "rider_assigned": False, "eta_minutes": None, "is_late": False, "reason_codes": []}
        final = {**facts, "reply": "Your food is ready and we are finding a rider."}
        texts = [None, final, {"unsupported": [], "supported": True}]
        first = len(sent) == 1
        return httpx2.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": sent[-1]["model"], "stop_sequence": None,
            "content": blocks if first else [{"type": "text", "text": json.dumps(texts[len(sent) - 1])}],
            "stop_reason": "tool_use" if first else "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1}})  # fmt: skip

    fake_network = httpx2.AsyncClient(transport=httpx2.MockTransport(api))
    monkeypatch.setattr(settings, "support_enabled", True)
    monkeypatch.setattr(agent, "_CLIENT", anthropic.AsyncAnthropic(api_key="test-only", http_client=fake_network))
    a = await actors(client)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    body = await ask(client, a["customers"][0], "Where is my order?", order)
    assert body["source"] == "claude" and body["model"] == "claude-opus-5-5"
    first, _, judgement = sent
    assert judgement["model"] == "claude-haiku-5-5" and "fallbacks" not in judgement
    assert "we are finding a rider" in judgement["messages"][0]["content"] and '"status": "READY"' in judgement["messages"][0]["content"]
    assert first["output_config"]["format"]["type"] == "json_schema" and first["output_config"]["effort"] == "low"
    assert first["fallbacks"] == "default" and first["headers"]["anthropic-beta"] == "server-side-fallback-2026-07-01"
    assert all(tool["strict"] and tool["input_schema"]["additionalProperties"] is False for tool in first["tools"])


async def test_fallback_is_built_from_the_data_when_claude_is_unavailable(client):
    order, cust = await picked_up_order(client)
    body = await ask(client, cust, "Where is my order?")  # no order_id: the latest order
    assert body["source"] == "fallback" and body["order_id"] == order["id"]
    assert body["status"] == "PICKED_UP" and "km from you" in body["answer"] and body["eta_minutes"]


async def test_fallback_says_what_an_order_is_really_waiting_for(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    order = await place(client, cust, rest)
    unpaid = (await ask(client, cust, "Why is it late?", order))["answer"]
    assert "waiting for the payment" in unpaid and "as expected" not in unpaid and "not late" not in unpaid
    await pay(client, order)
    cooking = (await ask(client, cust, "Why is it so slow?", order))["answer"]
    assert "preparing your food" in cooking and "It is not late" in cooking


async def test_why_late_names_the_real_cause(client):
    a = await actors(client)
    cust = a["customers"][0]
    order = await ready_order(client, cust, a["restaurants"][0])
    async with session_factory()() as s, s.begin():
        for _ in range(2):
            s.add(OrderEvent(order_id=uuid.UUID(order["id"]), type="offer_expired", data={"reason": "timeout"}))
    body = await ask(client, cust, "Why is it late?", order)
    assert body["delay"]["primary"]["code"] == "RIDERS_NOT_ACCEPTING"
    assert "did not accept in time" in body["answer"]


async def test_cannot_ask_about_someone_elses_order(client):
    a = await actors(client, customers=2)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    r = await client.post("/api/support/ask", json={"order_id": order["id"], "question": "where?"}, headers=auth(a["customers"][1]))
    assert r.status_code == 403


async def test_ops_delay_view_classifies_late_orders(client):
    a = await actors(client)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    async with session_factory()() as s, s.begin():
        s.add(OrderEvent(order_id=uuid.UUID(order["id"]), type="no_rider_available", data={"surge": {"level": "surge"}}))
    r = await client.get("/api/ops/delays?include_on_time=true", headers=auth(an_admin()))
    body = r.json()
    assert r.status_code == 200 and body["count"] == 1
    codes = [x["code"] for x in body["orders"][0]["reasons"]]
    assert "NO_RIDER_NEARBY" in codes and "HIGH_DEMAND" in codes
    assert (await client.get("/api/ops/delays", headers=auth(a["customers"][0]))).status_code == 403
