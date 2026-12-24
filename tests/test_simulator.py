"""The load simulator's own verdict: a run that proves nothing must not pass."""

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from scripts import simulate
from scripts.simulate import Outcome, problems


def good_run(**changes: object) -> Outcome:
    base = dict(expected=300, created=300, paid=300, ready=300, checked=300, assigned=300, placing_seconds=121.0, duration=120.0)
    return Outcome(**{**base, **changes})


def test_a_clean_run_passes():
    assert problems(good_run()) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"created": 0, "paid": 0, "ready": 0, "checked": 0, "assigned": 0, "errors": {"create:500": 300}},
        {"created": 299},
        {"paid": 299},
        {"ready": 299},
        {"errors": {"network:ReadTimeout": 1}},
        {"checked": 299},
        {"assigned": 200},
        {"crashed": ["rider: KeyError('x')"]},
        {"placing_seconds": 200.0},
        {"double": 1},
        {"mismatched": 1},
        {"over_capacity": 1},
        {"server_invariants": None},
        {"server_invariants": {"riders_over_capacity": 1, "orders_with_two_accepted_offers": 0}},
        {"needless_waits": 1},
        {"waiting_checks": 0},
        {"streams_lost": 1},
        {"streams_wrong": ["a: the customer saw READY, and it is DELIVERED"]},
    ],
    ids=str,
)
def test_anything_missing_broken_or_unverified_fails(changes):
    assert problems(good_run(**changes))


def test_without_an_admin_login_the_run_only_passes_when_that_was_asked_for():
    unseen = {"server_invariants": None, "waiting_checks": 0}
    assert problems(good_run(**unseen))
    assert problems(good_run(**unseen, client_only=True)) == []


# ---------- --strict

FAST = {"p50": 0.04, "p95": 0.09, "p99": 0.16, "max": 1.4}
STRICT = {"created_in_time": 300, "paid_in_time": 300, "first_offer": FAST, "any_first_offer": FAST, "streams": 20, "streams_opened": 20, "placing_seconds": 120.0}


def test_a_flawless_run_passes_even_when_nothing_is_forgiven():
    assert problems(good_run(**STRICT), strict=True) == []
    # Two orders without a rider are fine if there is a reason for both.
    assert problems(good_run(**STRICT, assigned=298, explained=2), strict=True) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"assigned": 294, "placing_seconds": 130.0},  # both are forgiven without --strict
        {"assigned": 299},
        {"assigned": 299, "unexplained": ["a: 3 free riders within 8 km"]},
        {"created_in_time": 299},
        {"paid_in_time": 299},
        {"placing_seconds": 121.5},
        {"first_offer": {**FAST, "p95": 0.6}},
        {"first_offer": {**FAST, "p99": 1.2}},
        {"first_offer": None},
        {"any_first_offer": {**FAST, "p95": 0.6}},  # those that found a rider at once were quick, but many did not
        {"any_first_offer": {**FAST, "p99": 1.2}},
        {"any_first_offer": None},
        {"streams_broken": 1},
        {"streams_opened": 19},
        {"streams_without_updates": 1},
        {"streams": 0, "streams_opened": 0},
        {"client_only": True},
        {"errors": {"ping:429": 1}},
        {"double": 1},
    ],
    ids=str,
)
def test_strict_forgives_nothing(changes):
    assert problems(good_run(**{**STRICT, **changes}), strict=True)


def test_what_strict_adds_is_forgiven_without_it():
    assert problems(good_run(assigned=294, placing_seconds=130.0, streams_broken=4)) == []


def test_when_a_server_is_killed_on_purpose_streams_may_break_but_have_to_come_back():
    killed = {**STRICT, "streams_broken": 4, "streams_may_break": True}
    assert problems(good_run(**killed), strict=True) == []
    assert problems(good_run(**killed, streams_lost=1), strict=True)
    assert problems(good_run(**killed, streams_wrong=["a: the customer saw READY, and it is DELIVERED"]), strict=True)


async def test_only_its_own_orders_can_wait_needlessly(monkeypatch):
    """Orders left behind by somebody else say nothing about this run; its own must not go unnoticed."""
    now = datetime.now(UTC)
    here = {"lat": 12.97, "lng": 77.59}
    waiting = {"status": "READY", "rider_id": None, "has_open_offer": False, "ready_at": (now - timedelta(seconds=20)).isoformat(),
               "pickup": here, "reach_km": 8, "fleet": "f"}  # fmt: skip
    rider = {"id": "r", **here, "fleet": "f", "active_orders": 0, "open_offers": 0, "capacity": 2}
    sim = simulate.Sim(SimpleNamespace(seed=1), None)
    sim.admin = {}
    sim.s.order_ids.append(("ours", {}))
    looks = 0

    async def call(method: str, url: str, **_: object) -> httpx.Response:
        nonlocal looks
        looks += 1
        if looks >= 8:
            sim.stop.set()
        orders = [{**waiting, "id": "ours"}, {**waiting, "id": "somebody else's"}]
        return httpx.Response(200, json={"orders": orders} if "orders" in url else {"riders": [rider]})

    async def no_time(_: float) -> None:
        pass

    monkeypatch.setattr(sim, "call", call)
    monkeypatch.setattr(simulate.asyncio, "sleep", no_time)
    await sim.watch_waiting_orders()
    assert [found["order_id"] for found in sim.s.needless_waits] == ["ours"]


# ---------- live streams that break off


class Sent(httpx.AsyncByteStream):
    """What one connection brings, and how it ends: with an error, without a word, or not at all."""

    def __init__(self, *events: dict, then: Exception | None = None, stays_open: bool = False, half: str = "") -> None:
        self.events, self.then, self.stays_open, self.half = events, then, stays_open, half

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"retry: 3000\n\n: keepalive\n\n"
        for event in self.events:
            yield f"id: 1\ndata: {json.dumps(event)}\n\n".encode()
        yield self.half.encode()
        if self.then:
            raise self.then
        if self.stays_open:
            await asyncio.sleep(3600)


def a_server(*connections: Sent | int, order_is: str = "DELIVERED") -> tuple[simulate.Sim, list[str]]:
    """A simulator in front of a server that answers like this, one connection after the other. A number is an error."""
    left, asked = list(connections), []

    async def answer(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/track"):
            return httpx.Response(200, json={"status": order_is})
        asked.append(request.url.path)
        now = left.pop(0)
        return httpx.Response(now) if isinstance(now, int) else httpx.Response(200, stream=now)

    options = SimpleNamespace(seed=1, expect_interruptions=False)
    sim = simulate.Sim(options, httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://test"))
    sim.s.order_ids.append(("one", {"token": "t"}))
    return sim, asked


READY, DELIVERED = {"type": "snapshot", "status": "READY"}, {"type": "status", "status": "DELIVERED"}
RESTARTING = {"type": "closed", "reason": "restarting"}


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    """How long the simulator waited before it came back, without waiting."""
    waited, sleep = [], asyncio.sleep

    async def note(seconds: float) -> None:
        if seconds < 3600:
            waited.append(seconds)
        await sleep(0 if seconds < 3600 else seconds)

    monkeypatch.setattr(simulate.asyncio, "sleep", note)
    return waited


@pytest.mark.parametrize(
    ("first", "why"),
    [
        (Sent(READY, then=httpx.RemoteProtocolError("peer closed connection")), "RemoteProtocolError"),
        (Sent(READY, then=httpx.ReadError("reset")), "ReadError"),
        (Sent(READY, then=httpx.ReadTimeout("silent for too long")), "ReadTimeout"),
        (Sent(READY), "closed without a word"),
        (Sent(READY, half='data: {"type": "status", "sta'), "closed without a word"),
        (Sent(READY, RESTARTING), simulate.RESTART),
        (503, "answered 503"),
        (429, "answered 429"),
    ],
    ids=["cut", "reset", "silent", "closed", "closed in the middle of an event", "restarting", "broken", "too busy"],
)
async def test_a_stream_that_breaks_off_is_opened_again_and_ends_with_the_truth(waits, first, why):
    sim, asked = a_server(first, Sent(DELIVERED))
    await sim.watch("one", {"token": "t"})
    assert len(asked) == 2 and sim.s.streams["one"]["last_status"] == "DELIVERED" and not sim.s.errors
    found = sim.interruptions()
    assert (found["total"], found["recovered"], found["not_recovered"], found["why"]) == (1, 1, 0, {why: 1})
    assert await sim.wrong_at_the_end() == []


async def test_it_comes_back_after_longer_and_longer_waits_that_are_never_the_same(waits):
    sim, asked = a_server(Sent(READY), *[502] * 7, Sent(READY), Sent(DELIVERED))
    await sim.watch("one", {"token": "t"})
    assert len(asked) == 10 and sim.interruptions()["recovered"] == 2  # seven failed attempts are still one interruption
    for wait, most in zip(waits, [0.5, 1, 2, 4, 8, 8, 8, 8, 0.5], strict=True):  # and after a good connection from the start
        assert most / 2 <= wait <= most
    assert len(set(waits)) == len(waits)


@pytest.mark.parametrize("answer", [401, 403, 404])
async def test_asking_again_does_not_help_against_a_refusal(waits, answer):
    sim, asked = a_server(answer)
    await sim.watch("one", {"token": "t"})
    assert len(asked) == 1 and dict(sim.s.errors) == {f"stream:{answer}": 1}


async def test_a_stream_that_was_opened_elsewhere_is_left_closed(waits):
    sim, asked = a_server(Sent(READY, {"type": "closed", "reason": "opened_elsewhere"}))
    await sim.watch("one", {"token": "t"})
    assert len(asked) == 1 and sim.interruptions()["total"] == 0


async def test_a_stream_that_never_comes_back_is_lost_and_its_customer_left_with_something_wrong(monkeypatch):
    monkeypatch.setattr(simulate, "CATCH_UP_SECONDS", 0.3)
    monkeypatch.setattr(simulate, "RECONNECT_SECONDS", (0.01, 0.02))
    sim, asked = a_server(Sent(READY), *[502] * 1000)
    following = asyncio.create_task(sim.watch("one", {"token": "t"}))
    await asyncio.sleep(0.1)
    assert await sim.wrong_at_the_end() == ["one: the customer saw READY, and it is DELIVERED"]
    following.cancel()
    await asyncio.gather(following, return_exceptions=True)
    found = sim.interruptions()
    assert len(asked) > 5 and (found["total"], found["recovered"], found["not_recovered"]) == (1, 0, 1)


async def test_a_stream_that_looks_alive_and_says_nothing_is_noticed(monkeypatch):
    """The connection is fine and no error is ever raised, but the last message got lost."""
    monkeypatch.setattr(simulate, "CATCH_UP_SECONDS", 0.2)
    sim, _ = a_server(Sent(READY, stays_open=True))
    following = asyncio.create_task(sim.watch("one", {"token": "t"}))
    await asyncio.sleep(0.1)
    assert await sim.wrong_at_the_end() == ["one: the customer saw READY, and it is DELIVERED"]
    assert sim.interruptions()["total"] == 0
    following.cancel()


async def test_one_that_broke_off_just_before_the_end_is_neither_recovered_nor_lost(waits):
    sim, _ = a_server(Sent(READY), *[502] * 1000)
    following = asyncio.create_task(sim.watch("one", {"token": "t"}))
    for _ in range(50):
        await asyncio.sleep(0)
    following.cancel()
    await asyncio.gather(following, return_exceptions=True)
    found = sim.interruptions()
    assert (found["recovered"], found["not_recovered"], found["still_reconnecting_when_we_stopped"]) == (0, 0, 1)


# ---------- requests that die with their server


GONE, CUT = httpx.Response(502), httpx.RemoteProtocolError("Server disconnected without sending a response.")


def said(status: int, **body: object) -> httpx.Response:
    """The app itself: all its answers carry an id."""
    return httpx.Response(status, json=body, headers={"X-Request-ID": "one"})


def an_app(*answers: httpx.Response | Exception, killed_on_purpose: bool) -> tuple[simulate.Sim, list[str]]:
    left, asked = list(answers), []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.headers.get("Idempotency-Key", request.url.path))
        if isinstance(now := left.pop(0), Exception):
            raise now
        return now

    options = SimpleNamespace(seed=1, expect_interruptions=killed_on_purpose, accept_prob=1, race_accepts=2)
    return simulate.Sim(options, httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://test")), asked


@pytest.mark.parametrize(("lost", "name"), [(GONE, "502:orders"), (CUT, "network:RemoteProtocolError")], ids=["gateway", "cut"])
async def test_a_request_that_died_with_a_server_is_sent_again_only_if_one_is_killed_on_purpose(waits, lost, name):
    order = {"json": {}, "headers": {"Idempotency-Key": "my order"}}
    sim, asked = an_app(lost, lost, said(201), killed_on_purpose=True)
    answer = await sim.call("POST", "/api/orders", **order)
    assert answer is not None and answer.status_code == 201 and asked == ["my order"] * 3
    assert sim.s.sent_again == {name: 2} and not sim.s.errors and waits[1] > waits[0] / 2

    sim, asked = an_app(lost, said(201), killed_on_purpose=False)
    await sim.call("POST", "/api/orders", **order)
    assert len(asked) == 1 and sim.s.errors == {name: 1} and not sim.s.sent_again


async def test_what_the_app_itself_gets_wrong_is_an_error_whatever_was_killed(waits):
    sim, asked = an_app(said(503), said(200), killed_on_purpose=True)
    await sim.call("GET", "/api/riders/r/offers")
    assert len(asked) == 1 and sim.s.errors == {"503:riders": 1}


async def test_a_server_that_does_not_come_back_is_an_error(waits, monkeypatch):
    monkeypatch.setattr(simulate, "CATCH_UP_SECONDS", -1)
    sim, asked = an_app(GONE, killed_on_purpose=True)
    await sim.call("GET", "/api/riders/r/offers")
    assert len(asked) == 1 and sim.s.errors == {"502:riders": 1}


@pytest.mark.parametrize(
    ("answers", "killed_on_purpose", "taken", "errors"),
    [
        ([said(200), said(409, error={"code": "OFFER_ALREADY_ACCEPTED"})], False, 1, {}),
        ([GONE, said(409, error={"code": "OFFER_ALREADY_ACCEPTED"}), said(409, error={"code": "OFFER_ALREADY_ACCEPTED"})], True, 1, {}),
        ([GONE, said(409, error={"code": "OFFER_ALREADY_ACCEPTED"})], False, 0, {"502:riders": 1}),
        ([GONE, said(409, error={"code": "OFFER_EXPIRED"}), said(409, error={"code": "OFFER_EXPIRED"})], True, 0, {}),
        ([said(200), said(200)], False, 2, {}),
    ],
    ids=["a race", "the good answer died with the server", "it died and nobody was meant to", "too late", "a server that gives it away twice"],
)
async def test_a_rider_knows_whether_the_order_is_theirs(waits, answers, killed_on_purpose, taken, errors):
    sim, _ = an_app(*answers, killed_on_purpose=killed_on_purpose)
    jobs, here = [], {"lat": 12.97, "lng": 77.59}
    await sim.answer({"id": "r", "token": "t"}, jobs, [{"offer_id": "f", "order_id": "o", "pickup": here, "dropoff": here}])
    assert (len(jobs), sim.s.winners["o"], sim.s.load["r"], dict(sim.s.errors)) == (taken, ["r"] * taken, taken, errors)
