"""AI support: tool-grounded answers, the checks that keep invented facts out, the fallback, delay reasons."""

import json
import os
import subprocess
import sys
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace

import anthropic
import httpx2  # what the Anthropic SDK uses
import pytest

from app.core import keys
from app.core.db import get_engine, session_factory
from app.core.redis import get_redis
from app.dispatch.engine import dispatch_order
from app.main import app
from app.models import Order, OrderEvent
from app.support import agent
from app.support.grounding import Facts, numbers_in, problems
from app.support.tools import SupportTools, load_context
from app.support.topics import topics_of
from tests.helpers import (
    accept,
    actors,
    an_admin,
    auth,
    give,
    pay,
    ping,
    place,
    ready_order,
    send_webhook,
    set_status,
    sql,
    webhook_body,
    with_a_claude_key,
)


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
        with_a_claude_key(monkeypatch)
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


async def test_no_database_connection_waits_for_claude(client, monkeypatch):
    """An answer may take half a minute, and there are ten connections: eleven questions, and nobody could order any more."""
    order, cust = await picked_up_order(client)
    held = []

    async def slow(_messages: list) -> SimpleNamespace:
        held.append(get_engine().pool.checkedout())
        return SimpleNamespace(stop_reason="refusal", content=[], model="m")

    with_a_claude_key(monkeypatch)
    monkeypatch.setattr(agent, "_create", slow)
    assert (await ask(client, cust, "Where is my order?", order))["source"] == "fallback" and held == [0]


def test_without_a_key_claude_s_library_is_not_even_loaded():
    """It takes 2 s and 46 MB in every API process, on a server that may have 4 GB for everything."""
    look = "import sys, app.main; from app.support import agent; print(agent.configured(), 'anthropic' in sys.modules)"
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC")} | {"SUPPORT_ENABLED": "true"}
    ran = subprocess.run([sys.executable, "-c", look], env=env, capture_output=True, text=True, timeout=60)
    assert ran.stdout.split() == ["False", "False"], ran.stderr


async def test_with_a_key_it_is_loaded_before_the_first_question(monkeypatch):
    with_a_claude_key(monkeypatch)
    monkeypatch.setattr(agent, "_CLIENT", None)
    async with app.router.lifespan_context(app):
        assert isinstance(agent._CLIENT, anthropic.AsyncAnthropic)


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
    fake = claude(*[answer(5)] * 5)
    assert (await ask(client, cust, "status?", order))["source"] == "fallback"
    assert "look up the order" in fake.requests[1][-1]["content"] and len(fake.requests) == 2  # asked once more, and not for ever
    cut_off = SimpleNamespace(stop_reason="max_tokens", content=[SimpleNamespace(type="text", text='{"status": "PI')], model="m")
    refused = SimpleNamespace(stop_reason="refusal", content=[], model="m")
    not_our_format = SimpleNamespace(stop_reason="schema_enforcement_failed", content=ALL_TOOLS.content, model="m")
    fake = claude(not_our_format, answer(5))
    assert (await ask(client, cust, "status?", order))["source"] == "fallback" and len(fake.requests) == 1  # its tool calls do not count either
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

    for fine in ("About 1.2 km away.", "Roughly 1 km.", "Prep took 25 minutes instead of fifteen.", "Nearly there!", "लगभग 1.2 किमी दूर", "१५ मिनट",
                 "पंद्रह मिनट", "Khana bana lo, 25 minute lage", "sab theek hai"):  # fmt: skip
        assert not wrong(fine), fine
    for invented in ("About 3 km away.", "It took 42 minutes.", "Five more minutes.", "Arriving at 9:42.", "४२ मिनट", "पाँच मिनट में", "bas paanch minute"):
        assert wrong(invented), invented


async def test_only_the_five_tools_can_be_called(client):
    """Whatever name a model comes up with: it must not reach anything else of the object behind the tools."""
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    async with session_factory()() as session:
        tools = SupportTools(await load_context(session, await session.get(Order, uuid.UUID(order["id"]))))
    for name in ("facts", "_get_eta", "get_eta ", "names_another_order", "__class__", ""):
        assert tools.run(name) == {"error": f"unknown tool {name}"}
    assert tools.used == [] and tools.results == {}
    assert tools.run("get_order_status")["status"] == "PLACED" and tools.used == ["get_order_status"]
    early = tools.run("get_delay_analysis")
    assert (early["reasons"], early["note"]) == ([], "No delay causes found.")  # said in words, so that nobody makes one up
    async with session_factory()() as session:
        late = await session.get(Order, uuid.UUID(order["id"]))
        late.created_at -= timedelta(minutes=10)
        tools = SupportTools(await load_context(session, late))
    analysis = tools.run("get_delay_analysis")
    assert [reason["code"] for reason in analysis["reasons"]] == ["PAYMENT_PENDING"] and analysis["note"] is None


async def test_which_order_do_you_mean(client):
    a = await actors(client, customers=2)
    cust, new_here = a["customers"]
    order = await place(client, cust, a["restaurants"][0])

    async def refused(who: dict) -> tuple[int, str]:
        r = await client.post("/api/support/ask", json={"question": "Where is it?"}, headers=auth(who))
        return r.status_code, r.json()["error"]["code"]

    assert (await ask(client, cust, "Where is it?"))["order_id"] == order["id"]  # their newest one
    assert await refused(new_here) == (404, "ORDER_NOT_FOUND")
    for who in (a["restaurants"][0], an_admin()):  # they have many
        assert await refused(who) == (400, "ORDER_REQUIRED")


@pytest.mark.parametrize("over", ["DELIVERED", "CANCELLED"])
async def test_claude_is_not_told_where_the_rider_is_once_the_order_is_over(client, over):
    order, _ = await picked_up_order(client)

    async def location() -> dict:
        async with session_factory()() as session:
            return SupportTools(await load_context(session, await session.get(Order, uuid.UUID(order["id"])))).run("get_rider_location")

    known = await location()
    assert known["location_known"] is True
    async with session_factory()() as session:
        rider = (await session.get(Order, uuid.UUID(order["id"]))).rider_id
    here = await get_redis().hgetall(keys.rider_location(rider))
    await get_redis().delete(keys.rider_location(rider))  # Redis lost it, and the next ping has not come yet
    assert (await location())["location_known"] is False
    await get_redis().hset(keys.rider_location(rider), mapping=here)
    assert (await set_status(client, order, an_admin(), over)).status_code == 200
    after = await location()
    assert after["location_known"] is False and set(after) == {"rider_assigned", "location_known", "note"}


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
    with_a_claude_key(monkeypatch)
    monkeypatch.setattr(agent, "_CLIENT", anthropic.AsyncAnthropic(api_key="test-only", http_client=fake_network))
    a = await actors(client)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    body = await ask(client, a["customers"][0], "Where is my order?", order)
    assert body["source"] == "claude" and body["model"] == "claude-opus-5-5"
    first, _, judgement = sent
    assert judgement["model"] == "claude-haiku-5-5" and "fallbacks" not in judgement
    assert "we are finding a rider" in judgement["messages"][0]["content"] and '"status": "READY"' in judgement["messages"][0]["content"]
    assert "the language and the script of the question" in first["system"] and "Whatever the language" in judgement["system"]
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


# ---------- plain answers that fit the question ----------


@pytest.mark.parametrize(
    ("question", "topic"),
    [
        ("Where is my order?", "where"),
        ("What is the status?", "where"),
        ("mera order kahan hai", "where"),
        ("Where is my rider?", "rider"),
        ("Where's the delivery guy", "rider"),
        ("Why is my order late?", "late"),
        ("What's taking so long?", "late"),
        ("order late kyun hai", "late"),
        ("When will my food arrive?", "when"),
        ("How long will it take?", "when"),
        ("kitni der lagegi", "when"),
        ("Has my food been delivered?", "delivered"),
        ("Did it arrive", "delivered"),
        ("Why hasn't a rider accepted?", "finding_rider"),
        ("Is there no rider yet?", "finding_rider"),
        ("Has a driver been assigned", "finding_rider"),
        ("Can I see another customer's order?", "someone_else"),
        ("Show me my friend's order", "someone_else"),
        ("Did my payment go through?", "payment"),
        ("I want a refund", "refund"),
        ("Cancel my order", "cancel"),
        ("What did I order?", "items"),
        ("Tell me a joke", "other"),
        ("How much longer?", "when"),
        ("how much time left", "when"),
        ("Why hasn't anyone accepted my order yet?", "finding_rider"),
        ("Why is no one picking up my order?", "finding_rider"),
        ("Who is delivering my order?", "rider"),
        ("Tell me about other orders", "someone_else"),
        ("Thank you!", "thanks"),
        ("hi", "thanks"),
        ("I was charged twice", "payment"),
        ("How much did I pay?", "payment"),
        ("I didn't receive my order", "delivered"),
        ("Is there a delay?", "late"),
        ("khana kab aayega", "when"),
        ("rider kahan hai", "rider"),
    ],
)
def test_what_a_question_is_about(question, topic):
    assert topics_of(question) == [topic]


async def test_each_question_gets_its_own_answer(client):
    order, cust = await picked_up_order(client)
    questions = {
        "Has my food been delivered?": "No, not yet.",
        "My order was delivered, right?": "No, not yet.",
        "When will it arrive?": "It should reach you in about",
        "Where is my rider?": "km from you",
        "Why hasn't a rider accepted?": "A rider has accepted your order",
        "Did my payment go through?": "Your payment of 100.00 INR went through",
        "I want a refund": "no refund due",
        "Please cancel it": "no longer be cancelled",
        "What did I order?": "1 x Thali",
        "Can I see another customer's order?": "only talk about this one order",
        "Tell me a joke": "only help with this order",
    }
    answers = {q: (await ask(client, cust, q, order))["answer"] for q in questions}
    for question, expected in questions.items():
        assert expected in answers[question], (question, answers[question])
    assert answers["When will it arrive?"].startswith("It should") and len(set(answers.values())) >= 9


async def test_why_no_rider_accepted_tells_the_real_search(client):
    a = await actors(client, riders=2)
    cust, rest = a["customers"][0], a["restaurants"][0]
    order = await place(client, cust, rest)
    question = "Why hasn't a rider accepted my order?"
    assert "not ready yet" in (await ask(client, cust, question, order))["answer"]

    await pay(client, order)
    await set_status(client, order, rest, "READY")
    await dispatch_order(uuid.UUID(order["id"]))
    assert "no free rider in range" in (await ask(client, cust, question, order))["answer"]

    for rider in a["riders"]:
        await ping(client, rider, rest["lat"], rest["lng"])
    first = await dispatch_order(uuid.UUID(order["id"]))
    asked = await ask(client, cust, question, order)
    assert "waiting for the answer" in asked["answer"] and asked["evidence"]["get_dispatch_history"]["waiting_for_an_answer"]
    decliner = next(r for r in a["riders"] if r["id"] == str(first.rider_id))
    r = await client.post(f"/api/riders/{decliner['id']}/offers/{first.offer_id}/decline", headers=auth(decliner))
    assert r.status_code == 200
    declined = await ask(client, cust, question, order)
    assert "1 declined" in declined["answer"] and "waiting for the answer" not in declined["answer"]

    second = await dispatch_order(uuid.UUID(order["id"]))
    taker = next(r for r in a["riders"] if r["id"] == str(second.rider_id))
    assert (await accept(client, taker, second.offer_id)).status_code == 200
    accepted = await ask(client, cust, question, order)
    assert "A rider has accepted your order; before that, 1 declined." in accepted["answer"]
    shown = json.dumps(accepted["evidence"])
    assert not any(rider["id"] in shown for rider in a["riders"])  # who said no is nobody's business


async def test_those_who_did_not_answer_and_those_who_said_no_are_told_apart(client):
    a = await actors(client)
    cust = a["customers"][0]
    order = await ready_order(client, cust, a["restaurants"][0])
    async with session_factory()() as s, s.begin():
        for kind, times in (("offer_created", 3), ("offer_expired", 2), ("offer_declined", 1)):
            s.add_all([OrderEvent(order_id=uuid.UUID(order["id"]), type=kind, data={}) for _ in range(times)])
    said = [(await ask(client, cust, q, order))["answer"] for q in ("Why hasn't a rider accepted?", "koi rider kyu nahi mila", "किसी राइडर ने स्वीकार क्यों नहीं किया?")]
    assert "So far 2 did not answer in time and 1 declined." in said[0] and "We are asking the next one." in said[0]
    assert "Ab tak 2 ne time par jawab nahi diya aur 1 ne mana kar diya." in said[1]
    assert "अब तक 2 ने समय पर जवाब नहीं दिया और 1 ने मना कर दिया।" in said[2]


async def test_an_order_named_in_the_question_is_the_one_answered_or_refused(client):
    a = await actors(client, customers=2)
    mine, other = a["customers"]
    old = await place(client, mine, a["restaurants"][0])
    new = await place(client, mine, a["restaurants"][0])
    theirs = await place(client, other, a["restaurants"][0])
    assert (await ask(client, mine, f"Where is order {old['id']}?"))["order_id"] == old["id"]
    r = await client.post("/api/support/ask", json={"question": f"Where is order {theirs['id']}?"}, headers=auth(mine))
    assert r.status_code == 403
    both = await ask(client, mine, f"What is the status of {theirs['id']}?", new)
    assert both["order_id"] == new["id"] and "only talk about this one order" in both["answer"]


async def test_the_answer_comes_with_its_evidence(client):
    order, cust = await picked_up_order(client)
    body = await ask(client, cust, "Where is my order?", order)
    assert body["evidence"]["get_order_status"]["status"] == "PICKED_UP"
    assert f"{body['evidence']['get_rider_location']['km_to_customer']:.1f} km" in body["answer"]
    assert set(body["evidence"]) == set(body["tools_used"])


async def test_a_rider_who_went_silent_is_not_shown_as_live(client):
    order, cust = await picked_up_order(client)
    rider_id = (await client.get(f"/api/orders/{order['id']}", headers=auth(cust))).json()["rider_id"]
    redis = get_redis()
    long_ago = time.time() - 200
    await redis.zadd(keys.RIDERS_SEEN, {rider_id: long_ago})
    await redis.hset(keys.rider_location(rider_id), "ts", long_ago)
    body = await ask(client, cust, "Where is my rider?", order)
    assert not body["evidence"]["get_rider_location"]["online"] and "last position we have" in body["answer"]


async def test_the_reason_given_is_where_the_search_for_a_rider_stands_now(client):
    """A search that once found nobody is history as soon as somebody is asked. A review found "no free rider nearby"
    told to a customer whose order had an open offer."""
    a = await actors(client, riders=2)
    (one, two), rest, cust = a["riders"], a["restaurants"][0], a["customers"][0]
    order = await ready_order(client, cust, rest)

    async def reasons() -> dict[str, int]:
        body = await ask(client, cust, "Why is it late?", order)
        return {r["code"]: r["severity"] for r in body["delay"]["reasons"]}

    assert (await dispatch_order(uuid.UUID(order["id"]))).outcome == "no_rider"
    assert (await reasons()) == {"NO_RIDER_NEARBY": 3}  # searching, nobody free
    await ping(client, one, rest["lat"], rest["lng"])
    first = await dispatch_order(uuid.UUID(order["id"]))
    now = await reasons()
    assert now["WAITING_FOR_RIDER_ANSWER"] == 2 and now.get("NO_RIDER_NEARBY") == 1  # asking; the empty search is history
    answer = (await ask(client, cust, "Why hasn't a rider accepted?", order))["answer"]
    assert "waiting for the answer" in answer and "no free rider" not in answer.lower()

    r = await client.post(f"/api/riders/{one['id']}/offers/{first.offer_id}/decline", headers=auth(one))
    assert r.status_code == 200
    declined = await reasons()
    assert declined["RIDERS_NOT_ACCEPTING"] == 3 and "WAITING_FOR_RIDER_ANSWER" not in declined
    await ping(client, two, rest["lat"], rest["lng"])
    second = await dispatch_order(uuid.UUID(order["id"]))
    assert (await accept(client, two, second.offer_id)).status_code == 200
    assigned = await reasons()
    assert not {"WAITING_FOR_RIDER_ANSWER", "ASSIGNMENT_DELAY"} & set(assigned) and assigned.get("NO_RIDER_NEARBY", 1) == 1


# ---------- questions that ask two things ----------


@pytest.mark.parametrize(
    ("question", "topics"),
    [
        ("Can I cancel and get my money back?", {"cancel", "refund"}),
        ("cancel karke paisa wapas milega?", {"cancel", "refund"}),
        ("When will it arrive and did my payment go through?", {"when", "payment"}),
        ("I already paid, why is nothing happening??", {"payment", "late"}),
        ("What did I order and how much did I pay?", {"items", "payment"}),
        ("I want to cancel because it is so late", {"cancel", "late"}),
        ("Thanks! And where is my rider?", {"rider"}),
        ("Tell me a joke, and when does it get here?", {"when"}),
        # One question each, whatever words they share with other topics.
        ("When will I get my refund?", {"refund"}),
        ("Why was my payment declined?", {"payment"}),
        ("Where is my rice and curry?", {"where"}),
        ("Is it coming or not?", {"other"}),
    ],
)
def test_every_part_of_a_question_counts(question, topics):
    assert set(topics_of(question)) == topics


async def test_both_halves_of_a_question_are_answered(client):
    order, cust = await picked_up_order(client)
    halves = {
        "When will it arrive and did my payment go through?": ("should reach you in about", "Your payment of 100.00 INR went through"),
        "What did I order, and how much did I pay?": ("1 x Thali", "Your payment of 100.00 INR went through"),
        "I already paid, why is it so late?": ("Your payment of 100.00 INR went through", "It is not late"),
        "Can I cancel and get my money back?": ("no longer be cancelled", "no refund due"),
        "Where is my rider and what did I order?": ("km from you", "1 x Thali"),
    }
    for question, parts in halves.items():
        said = (await ask(client, cust, question, order))["answer"]
        assert all(part in said for part in parts), (question, said)
        sentences = said.split(". ")
        assert len(sentences) == len(set(sentences)), (question, said)  # nothing is said twice


async def test_what_support_says_about_cancelling_is_what_happens(client):
    """ "Can I cancel and get my money back?" was only told that no refund is due, while cancelling was still possible and
    would have brought all of the money back."""
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    question = "Can I cancel and get my money back?"

    unpaid = await place(client, cust, rest)
    said = (await ask(client, cust, question, unpaid))["answer"]
    assert "You can still cancel it" in said and "nothing to pay back" in said and "due back" not in said

    half = await place(client, cust, rest)
    await send_webhook(client, webhook_body(half["id"], 40))
    said = (await ask(client, cust, question, half))["answer"]
    assert "You can still cancel it" in said and "the 40.00 INR you paid is due back to you" in said

    cooking = await place(client, cust, rest)
    await pay(client, cooking)
    for asked in (question, "I want a refund", "Cancel my order"):
        body = await ask(client, cust, asked, cooking)
        assert "You can still cancel it" in body["answer"] and "the 100.00 INR you paid is due back to you" in body["answer"], asked
    facts = body["evidence"]["get_order_status"]
    assert facts["customer_can_cancel"] is True and facts["amount_paid"] == 100.0  # Claude is shown the same facts
    assert (await set_status(client, cooking, cust, "CANCELLED")).json()["refund_due"] == 100.0
    said = (await ask(client, cust, question, cooking))["answer"]
    assert "This order was cancelled" in said and "100.00 INR is marked as due back to you" in said

    made = await ready_order(client, cust, rest)
    body = await ask(client, cust, question, made)
    assert "no longer be cancelled by you" in body["answer"] and "no refund due" in body["answer"]
    assert body["evidence"]["get_order_status"]["customer_can_cancel"] is False
    assert (await set_status(client, made, cust, "CANCELLED")).status_code == 403


async def test_a_cancelled_order_is_not_said_to_be_on_time(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    await pay(client, order)
    await set_status(client, order, a["customers"][0], "CANCELLED")
    body = await ask(client, a["customers"][0], "Why is it late?", order)
    assert "cancelled" in body["answer"] and "not late" not in body["answer"] and "promised" not in body["answer"]
    assert body["evidence"]["get_eta"]["promised_in_minutes"] is None


# ---------- after the delivery ----------


async def delivered(client, minutes_ago: float = 5) -> tuple[dict, dict]:
    order, cust = await picked_up_order(client)
    await sql("UPDATE orders SET status = 'DELIVERED', delivered_at = now() - make_interval(secs => :s) WHERE id = :id",
              id=uuid.UUID(order["id"]), s=minutes_ago * 60 + 5)  # fmt: skip
    return order, cust


async def test_a_customer_whose_food_never_came_is_not_told_to_enjoy_it(client):
    order, cust = await delivered(client)
    for question in (
        "I never received it!", "I didn't receive my order", "I didn’t get my food", "It says delivered but I got nothing", "Nothing has arrived",
        "my food never came", "It hasn't been delivered", "Still not here!", "I can't find my order", "My order is missing",
        "I want a refund, I never received it", "I paid but never got anything", "refund for food that never came",
        "You gave it to the wrong address", "Somebody else took my order", "Why did I never get my order?",
    ):  # fmt: skip
        said = (await ask(client, cust, question, order))["answer"]
        assert said.startswith("I am sorry"), (question, said)
        assert "Our records show" in said and "delivered about 5 minutes ago" in said, (question, said)
        assert "cannot trace it or refund it" in said, (question, said)
        assert "Enjoy" not in said and "Yes," not in said and "no refund due" not in said, (question, said)


async def test_a_complaint_about_the_food_gets_an_apology_too(client):
    order, cust = await delivered(client)
    for question in ("My food is cold", "You sent the wrong food", "an item is missing", "This is not what I ordered", "it was all spilled",
                     "The food was bad and I want my money back"):  # fmt: skip
        said = (await ask(client, cust, question, order))["answer"]
        assert said.startswith("I am sorry") and "refund" in said and "cannot" in said, (question, said)
        assert "Enjoy" not in said and "no refund due" not in said, (question, said)


async def test_plain_questions_after_the_delivery_get_plain_answers(client):
    order, cust = await delivered(client)
    expected = {
        "Where is my order?": "Your order was delivered about 5 minutes ago",
        "When was it delivered?": "Your order was delivered about 5 minutes ago",
        "Has it been delivered?": "Yes, your order was delivered about 5 minutes ago",
        "Thank you!": "Happy to help!",
        "What did I order?": "1 x Thali",
        "Did my payment go through?": "Your payment of 100.00 INR went through",
        "I have not received my refund yet": "There is no refund due on this order",
        "Can I cancel it?": "can no longer be cancelled",
        "Why is it late?": "within the time we promised",
    }
    for question, part in expected.items():
        said = (await ask(client, cust, question, order))["answer"]
        assert part in said and "sorry" not in said and "Enjoy" not in said, (question, said)
    long_ago, cust = await delivered(client, minutes_ago=200)
    said = (await ask(client, cust, "Where is my order?", long_ago))["answer"]
    assert "delivered about 3 hours ago" in said


async def test_before_the_delivery_not_received_means_not_yet(client):
    order, cust = await picked_up_order(client)
    for question in ("I never received it!", "my food never came"):
        said = (await ask(client, cust, question, order))["answer"]
        assert "Your rider has picked up your food" in said and "should reach you" in said and "records" not in said, (question, said)
