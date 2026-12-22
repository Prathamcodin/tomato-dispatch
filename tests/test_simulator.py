"""The load simulator's own verdict: a run that proves nothing must not pass."""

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
STRICT = {"created_in_time": 300, "paid_in_time": 300, "first_offer": FAST, "streams": 20, "streams_opened": 20, "placing_seconds": 120.0}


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
    assert problems(good_run(assigned=294, placing_seconds=130.0)) == []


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
