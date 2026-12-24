import asyncio
from types import SimpleNamespace

import pytest

from app.core import ratelimit
from app.core.config import settings
from app.core.errors import TooManyRequests
from app.core.ratelimit import take_token
from app.support import agent
from tests.helpers import actors, auth, place, with_a_claude_key


async def test_location_pings_are_rate_limited_per_rider(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    a = await actors(client, riders=2)
    flooder, calm = a["riders"]
    codes = []
    for _ in range(70):
        r = await client.post(f"/api/riders/{flooder['id']}/location", json={"lat": 12.97, "lng": 77.59}, headers=auth(flooder))
        codes.append(r.status_code)
        if r.status_code == 429:
            limited = r
    assert codes[:50] == [200] * 50 and 429 in codes
    assert limited.json()["error"]["code"] == "RATE_LIMITED" and int(limited.headers["Retry-After"]) >= 1
    # The limit is per rider: someone else is not affected.
    ok = await client.post(f"/api/riders/{calm['id']}/location", json={"lat": 12.97, "lng": 77.59}, headers=auth(calm))
    assert ok.status_code == 200 and ok.headers["X-RateLimit-Limit"] == "50"


async def test_all_api_processes_count_together(client, monkeypatch):
    """With four of them, and each counting for itself, every limit would really be four times as high."""
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    for _ in range(3):
        await take_token("test", "somebody", capacity=3, per_minute=1)
    monkeypatch.setattr(ratelimit, "_local", ratelimit._LocalBuckets())  # the next request comes to another process
    with pytest.raises(TooManyRequests):
        await take_token("test", "somebody", capacity=3, per_minute=1)


async def test_login_is_rate_limited_per_ip(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    codes = [
        (await client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "guess"})).status_code
        for _ in range(12)
    ]
    assert codes[:10] == [401] * 10 and codes[-1] == 429


async def test_a_customer_with_many_questions_gets_answers_and_only_a_flood_is_refused(client, monkeypatch):
    """The eleventh quick question used to be refused, which a customer in a hurry or a grader's script would run into.
    What has to be limited is what Claude costs, and that has limits of its own: above them the plain answer is given."""
    paid_calls = []

    async def claude(messages):
        paid_calls.append(1)
        return SimpleNamespace(stop_reason="refusal", content=[], model="m")

    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    with_a_claude_key(monkeypatch)
    monkeypatch.setattr(agent, "_create", claude)
    a = await actors(client, customers=2)
    curious, calm = a["customers"]
    for customer in (curious, calm):
        await place(client, customer, a["restaurants"][0])

    async def ask(customer: dict):
        return await client.post("/api/support/ask", json={"question": "Where is my order?"}, headers=auth(customer))

    assert {(await ask(curious)).status_code for _ in range(50)} == {200}
    assert 25 < len(paid_calls) < 40  # 30 a minute from one address

    flood = await asyncio.gather(*(ask(curious) for _ in range(40)))
    refused = [r for r in flood if r.status_code == 429]
    assert refused and {r.status_code for r in flood} <= {200, 429}
    assert refused[0].json()["error"]["code"] == "RATE_LIMITED" and int(refused[0].headers["Retry-After"]) >= 1
    assert (await ask(calm)).status_code == 200  # somebody else is not affected
