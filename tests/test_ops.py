"""What admins see: the live map, and which orders are late and why, before and after they are delivered."""

import asyncio
import random
import re
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.core import keys
from app.core.config import settings
from app.core.redis import get_redis
from app.dispatch.engine import dispatch_order
from app.dispatch.worker import run_job
from app.main import create_app
from app.models import Order, OrderEvent
from app.ops import live
from app.support.delays import LABELS, classify
from app.tracking.eta import promised_seconds
from tests.helpers import actors, an_admin, auth, give, pay, ping, place, ready_order, set_status, sql

MINUTE = 60


async def test_the_ops_page_never_runs_anything_a_user_typed(client):
    """Riders choose their own names. One that contained HTML once ran in the admin's page and could read their token."""
    page = await client.get("/ops")
    policy = dict(part.strip().split(" ", 1) for part in page.headers["Content-Security-Policy"].split(";"))
    assert "unsafe-inline" not in policy["script-src"] and policy["default-src"] == "'none'" and policy["connect-src"] == "'self'"
    scripts = re.findall(r"<script([^>]*)>(.*?)</script>", page.text, re.S)
    assert scripts and not any(body.strip() for _, body in scripts), "the policy forbids inline scripts"
    assert not re.search(r"\son\w+=", page.text), "and inline event handlers"
    assert all("integrity=" in tag for tag in re.findall(r"<(?:script|link)[^>]*https://[^>]*>", page.text))

    source = re.search(r'<script src="(/[^"]+)"', page.text)
    script = await client.get(source.group(1))
    assert script.status_code == 200 and "javascript" in script.headers["content-type"]
    tooltips = re.findall(r"\.bindTooltip\((.{6})", script.text)
    assert tooltips and set(tooltips) == {"label("}  # an element with text in it, never a string of HTML


# ---------- open orders ----------


async def test_unpaid_orders_do_not_hide_the_late_ones(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    unpaid = await place(client, cust, rest)
    columns = (
        "customer_id, restaurant_id, status, payment_status, items, total, currency, pickup_lat, pickup_lng, "
        "dropoff_lat, dropoff_lng, prep_minutes, version, dispatch_attempts"
    )
    await sql(
        f"INSERT INTO orders (id, created_at, updated_at, promised_at, {columns}) "
        f"SELECT gen_random_uuid(), now() - interval '9 days', now(), now() - interval '9 days', {columns} "
        "FROM orders, generate_series(1, 250) WHERE orders.id = :id",
        id=uuid.UUID(unpaid["id"]),
    )
    late, very_late = [await ready_order(client, cust, rest) for _ in range(2)]
    for order, minutes in ((late, 5), (very_late, 50)):
        await sql(f"UPDATE orders SET promised_at = now() - interval '{minutes} minutes' WHERE id = :id", id=uuid.UUID(order["id"]))

    body = (await client.get("/api/ops/delays", headers=auth(an_admin()))).json()
    assert [o["order_id"] for o in body["orders"][:2]] == [very_late["id"], late["id"]]
    assert body["count"] == 200 and body["truncated"] is True  # there are more than the limit, and it says so
    everything = (await client.get("/api/ops/delays?limit=1000", headers=auth(an_admin()))).json()
    assert everything["count"] >= 252 and everything["truncated"] is False


async def test_the_reasons_of_an_open_order_come_from_where_its_rider_is_now(client):
    a = await actors(client, riders=1)
    rest, rider = a["restaurants"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, a["customers"][0], rest)
    await give(client, order, rider)
    await sql("UPDATE orders SET promised_at = now() - interval '10 minutes'")

    async def reasons() -> set[str]:
        (seen,) = (await client.get("/api/ops/delays", headers=auth(an_admin()))).json()["orders"]
        return {reason["code"] for reason in seen["reasons"]}

    assert await reasons() == set()  # they are there, and we hear from them
    await ping(client, rider, rest["lat"] + 0.04, rest["lng"])
    assert await reasons() == {"RIDER_FAR_FROM_RESTAURANT"}
    await get_redis().zadd(keys.RIDERS_SEEN, {rider["id"]: time.time() - 90})
    await get_redis().hset(keys.rider_location(rider["id"]), "ts", time.time() - 90)
    assert await reasons() == {"RIDER_OFFLINE"}


# ---------- delivered orders ----------

SLOW_KITCHEN = {"created": 75, "paid": 74, "accepted": 74, "ready": 10, "assigned": 9, "picked_up": 8, "delivered": 0, "promised": 30}


async def delivered_order(client, a: dict, minutes_ago: dict[str, float]) -> dict:
    """A delivered order whose steps happened that many minutes ago."""
    cust, rest, rider = a["customers"][0], a["restaurants"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    await give(client, order, rider)
    for status in ("PICKED_UP", "DELIVERED"):
        assert (await set_status(client, order, rider, status)).status_code == 200
    times = ", ".join(f"{step}_at = now() - interval '{minutes * 60} seconds'" for step, minutes in minutes_ago.items())
    await sql(f"UPDATE orders SET {times} WHERE id = :id", id=uuid.UUID(order["id"]))
    return order


async def test_a_late_delivery_stays_visible_with_its_reason(client):
    a = await actors(client, riders=1)
    late = await delivered_order(client, a, SLOW_KITCHEN)
    in_time = await delivered_order(client, a, {"promised": -5})
    two_days = {step: minutes + 48 * 60 for step, minutes in SLOW_KITCHEN.items()}
    long_ago = await delivered_order(client, a, {**two_days, "updated": 48 * 60})

    async def delays(query: str = "") -> dict:
        return (await client.get(f"/api/ops/delays{query}", headers=auth(an_admin()))).json()

    body = await delays()
    assert body["count"] == 0 and body["orders"] == []  # nothing left to act on
    done = body["delivered_late"]
    assert done["count"] == 1 and done["truncated"] is False and done["primary_causes"] == {"KITCHEN_DELAY": 1}
    (seen,) = done["orders"]
    assert seen["order_id"] == late["id"] and seen["status"] == "DELIVERED"
    assert seen["is_late"] and seen["minutes_late"] == 30 and "took 64 min" in seen["primary"]["detail"]
    week = (await delays("?delivered_hours=168"))["delivered_late"]["orders"]
    assert [o["order_id"] for o in week] == [late["id"], long_ago["id"]]  # the latest first, and never the one in time
    assert in_time["id"] not in str(week)
    assert (await delays("?delivered_hours=168&limit=1"))["delivered_late"]["truncated"] is True
    assert (await delays("?delivered_hours=0"))["delivered_late"]["count"] == 0


async def test_why_was_it_late_gets_an_answer_after_the_delivery(client):
    a = await actors(client, riders=1)
    cust = a["customers"][0]

    async def ask(order: dict, question: str) -> dict:
        r = await client.post("/api/support/ask", json={"order_id": order["id"], "question": question}, headers=auth(cust))
        assert r.status_code == 200 and r.json()["source"] == "fallback"
        return r.json()

    late = await delivered_order(client, a, SLOW_KITCHEN)
    body = await ask(late, "Why was it late?")
    assert "delivered about 30 minutes later than we promised" in body["answer"]
    assert "the kitchen was slower than usual" in body["answer"] and "took 64 min" in body["answer"]
    assert "Enjoy" not in body["answer"] and body["delay"]["primary"]["code"] == "KITCHEN_DELAY"
    assert "Your order was delivered" in (await ask(late, "Where is my order?"))["answer"]

    in_time = await delivered_order(client, a, {"promised": -5})
    assert "within the time we promised" in (await ask(in_time, "Why was it late?"))["answer"]
    barely = await delivered_order(client, a, {"delivered": 0, "promised": 0.5})
    assert "less than a minute later than we promised" in (await ask(barely, "Why was it late?"))["answer"]


# ---------- the reasons themselves ----------

# Each part of a delivery: the step that ends it, how long it usually takes, what the promise allows, its reason.
PARTS = {
    "payment": ("paid_at", 30, 60, "PAYMENT_PENDING"),
    "confirmation": ("accepted_at", 30, 60, "RESTAURANT_CONFIRMATION_DELAY"),
    "kitchen": ("ready_at", 15 * MINUTE, 15 * MINUTE, "KITCHEN_DELAY"),
    "finding a rider": ("assigned_at", 60, 120, "ASSIGNMENT_DELAY"),
    "collecting": ("picked_up_at", 90, 90, "SLOW_PICKUP"),
    "the ride": ("delivered_at", 468, 468, "SLOW_RIDE"),  # 2 km x 1.3 at 20 km/h
}


def finished(took: dict[str, float]) -> Order:
    """A delivered order (2 km away, 15 minutes in the kitchen) whose parts took the usual time, or what is given."""
    order = Order(
        id=uuid.uuid4(), customer_id=uuid.uuid4(), restaurant_id=uuid.uuid4(), rider_id=uuid.uuid4(), status="DELIVERED",
        payment_status="PAID", total=Decimal(100), version=9, prep_minutes=15,
        pickup_lat=12.97, pickup_lng=77.59, dropoff_lat=12.98798, dropoff_lng=77.59,
    )  # fmt: skip
    at = order.created_at = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    order.promised_at = at + timedelta(seconds=promised_seconds((12.97, 77.59), (12.98798, 77.59), 15))
    for part, (step, usual, _, _) in PARTS.items():
        at += timedelta(seconds=took.get(part, usual))
        setattr(order, step, at)
    return order


@pytest.mark.parametrize("part", PARTS)
def test_each_part_of_a_delivery_can_be_the_reason(part):
    report = classify(finished({part: 40 * MINUTE}), [], None)
    main = report["primary"]
    assert report["is_late"] and main["code"] == PARTS[part][3] and main["severity"] == 3 and "40 min" in main["detail"]
    assert [r["code"] for r in report["reasons"]] == [main["code"]]
    assert "yet" not in main["label"] and "Waiting" not in main["label"]  # it is over


def test_every_late_delivery_has_one_main_reason_the_part_that_overran_most():
    rng, late = random.Random(7), 0
    for _ in range(3000):
        took = {part: usual * rng.choice((0.2, 0.8, 1, 1, 1.3, 2, 4)) for part, (_, usual, _, _) in PARTS.items()}
        report = classify(finished(took), [], None)
        severities = [r["severity"] for r in report["reasons"]]
        assert severities == sorted(severities, reverse=True) and {r["code"] for r in report["reasons"]} <= set(LABELS)
        if report["is_late"]:
            late += 1
            assert severities.count(3) == 1
            overran = {code: took[part] - allowed for part, (_, _, allowed, code) in PARTS.items()}
            assert overran[report["primary"]["code"]] == pytest.approx(max(overran.values()), abs=1), took
    assert 300 < late < 2700
    assert classify(finished({}), [], None)["reasons"] == []  # in time, and nothing to explain


def test_a_rider_who_gave_up_and_a_busy_evening_are_remembered():
    events = [
        OrderEvent(type="rider_released", data={}),
        OrderEvent(type="offer_created", data={"surge": {"level": "surge"}}),
    ]
    report = classify(finished({"finding a rider": 30 * MINUTE}), events, None)
    assert report["primary"]["code"] == "RIDER_REASSIGNED" and "30 min" in report["primary"]["detail"]
    labels = {r["code"]: r["label"] for r in report["reasons"]}
    assert labels == {"RIDER_REASSIGNED": LABELS["RIDER_REASSIGNED"], "HIGH_DEMAND": "It was very busy"}


def test_an_open_order_remembers_the_parts_that_are_over():
    """Paid 25 minutes after it was placed: late while it is still cooking, and not because of the kitchen."""
    order = finished({"payment": 25 * MINUTE})
    order.status, order.rider_id = "ACCEPTED", None
    order.ready_at = order.assigned_at = order.picked_up_at = order.delivered_at = None
    report = classify(order, [], None, now=order.promised_at.timestamp() + 60)
    assert report["is_late"] and [(r["code"], r["severity"]) for r in report["reasons"]] == [("PAYMENT_PENDING", 2)]
    assert "25 min" in report["primary"]["detail"]


# ---------- the public live map ----------


async def test_anybody_can_watch_the_test_riders_but_learns_nothing_about_real_people(client):
    live.latest.made_at = 0.0
    a = await actors(client, riders=2)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    await give(client, order, rider)
    await ready_order(client, cust, rest)

    signup = {"email": "real@example.com", "password": "a-long-password-1", "name": "Real Person", "role": "rider"}
    real = (await client.post("/api/auth/register", json=signup)).json()
    me = (await client.get("/api/auth/me", headers={"Authorization": f"Bearer {real['access_token']}"})).json()
    await ping(client, {"id": me["id"], "token": real["access_token"]}, 28.6, 77.2)

    r = await client.get("/api/live/map")  # no login
    body = r.json()
    assert r.status_code == 200 and [x["active_orders"] for x in body["riders"]] == [1]
    assert body["numbers"]["riders_online"] == 2 and len(body["orders"]) == 2
    carried = next(o for o in body["orders"] if o["has_rider"])
    assert carried["rider_id"] == body["riders"][0]["id"] == 1
    secret = [order["id"], rider["id"], cust["id"], rest["id"], me["id"], "Real Person", "28.6", "refund"]
    assert not [s for s in secret if s in r.text]

    page = await client.get("/live")
    assert page.status_code == 200 and "Content-Security-Policy" in page.headers
    assert (await client.get("/api/ops/riders")).status_code == 401


async def test_the_admin_sees_every_online_rider_and_what_they_have(client):
    a = await actors(client, riders=3)
    rest, (busy, asked, _offline) = a["restaurants"][0], a["riders"]
    await ping(client, busy, rest["lat"], rest["lng"])
    await give(client, await ready_order(client, a["customers"][0], rest), busy)
    await ping(client, asked, rest["lat"], rest["lng"])
    await sql("UPDATE riders SET capacity = 1 WHERE id = :id", id=uuid.UUID(busy["id"]))
    await dispatch_order(uuid.UUID((await ready_order(client, a["customers"][0], rest))["id"]))
    seen = (await client.get("/api/ops/riders", headers=auth(an_admin()))).json()
    assert seen["count"] == 2
    assert {r["id"]: (r["active_orders"], r["open_offers"], r["capacity"], r["lat"], r["lng"], r["speed_kmh"]) for r in seen["riders"]} == {
        busy["id"]: (1, 0, 1, rest["lat"], rest["lng"], 0.0),
        asked["id"]: (0, 1, 2, rest["lat"], rest["lng"], 0.0),
    }
    assert all(r["name"] and r["fleet"] for r in seen["riders"])


async def test_the_overview_adds_up(client):
    a = await actors(client, riders=3, capacity=1)
    cust, rest, (first, second, far) = a["customers"][0], a["restaurants"][0], a["riders"]
    empty = (await client.get("/api/ops/overview", headers=auth(an_admin()))).json()
    assert empty["orders_by_status"] == {} and empty["avg_seconds_ready_to_assigned"] is None and empty["first_offer_ms"] is None
    await ping(client, first, rest["lat"], rest["lng"])
    delivered = await ready_order(client, cust, rest)
    await give(client, delivered, first)
    for status in ("PICKED_UP", "DELIVERED"):
        await set_status(client, delivered, first, status)
    await sql("UPDATE orders SET assigned_at = ready_at + interval '30 seconds'")
    await ping(client, second, rest["lat"] + 0.001, rest["lng"])
    asked = await ready_order(client, cust, rest)
    await run_job((await get_redis().xrange(keys.DISPATCH_STREAM))[-1][1])  # as a worker does it, with a stopwatch
    await place(client, cust, rest)
    cancelled = await place(client, cust, rest)
    await pay(client, cancelled)
    await set_status(client, cancelled, cust, "CANCELLED")
    await ping(client, far, rest["lat"] + 0.02, rest["lng"])
    seen = (await client.get("/api/ops/overview", headers=auth(an_admin()))).json()
    assert seen["orders_by_status"] == {"DELIVERED": 1, "READY": 1, "PLACED": 1, "CANCELLED": 1}
    assert (seen["riders_online"], seen["open_offers"], seen["offers_by_outcome"]) == (3, 1, {"ACCEPTED": 1, "PENDING": 1})
    assert seen["avg_seconds_ready_to_assigned"] == 30.0 and seen["first_offer_ms"] > 0
    assert (seen["refunds_due"], seen["refund_amount_due"]) == (1, cancelled["total"])
    assert seen["invariants"] == {"orders_with_two_accepted_offers": 0, "riders_over_capacity": 0}
    await sql("ALTER TABLE riders DROP CONSTRAINT ck_riders_load_within_capacity")  # so that a broken rule can be seen at all
    await sql("DROP INDEX uq_offers_one_accepted_per_order")
    try:
        await sql("UPDATE riders SET active_orders = 2 WHERE id = :id", id=uuid.UUID(far["id"]))
        await sql("UPDATE offers SET status = 'ACCEPTED', order_id = :id", id=uuid.UUID(asked["id"]))
        broken = (await client.get("/api/ops/overview", headers=auth(an_admin()))).json()["invariants"]
        assert broken == {"orders_with_two_accepted_offers": 1, "riders_over_capacity": 1}
        assert "RULE_BROKEN" in {p["code"] for p in (await client.get("/api/ops/health", headers=auth(an_admin()))).json()["problems"]}
    finally:
        await sql("DELETE FROM offers")
        await sql("UPDATE riders SET active_orders = 0")
        await sql("ALTER TABLE riders ADD CONSTRAINT ck_riders_load_within_capacity CHECK (active_orders >= 0 AND active_orders <= capacity)")
        await sql("CREATE UNIQUE INDEX uq_offers_one_accepted_per_order ON offers (order_id) WHERE status = 'ACCEPTED'")


async def test_many_viewers_cost_one_look(client, monkeypatch):
    live.latest.made_at, looks = 0.0, []

    async def look(session):
        looks.append(1)
        return {"numbers": {}, "riders": [], "orders": []}

    monkeypatch.setattr(live, "_look", look)
    answers = await asyncio.gather(*(client.get("/api/live/map") for _ in range(20)))
    assert {r.status_code for r in answers} == {200} and len(looks) == 1


async def test_the_first_address_is_a_page_for_people_and_json_for_programs(client):
    program = await client.get("/")
    assert program.json()["docs"] == "/docs" and program.json()["live_map"] == "/live"
    page = await client.get("/", headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "script-src 'self';" in page.headers["Content-Security-Policy"] and "Accept" in page.headers["Vary"]


@pytest.mark.parametrize("address", ["/", "/evening", "/live"])
async def test_a_page_and_everything_it_loads_is_there(client, address):
    """Down to the last script that a script imports. (That they also work: node scripts/checks.mjs, which CI runs.)"""
    page = await client.get(address, headers={"Accept": "text/html"})
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    policy = page.headers["Content-Security-Policy"]
    assert "default-src 'none'" in policy and "unsafe-inline" not in policy.split("script-src")[1].split(";")[0]
    assert not re.search(r"\son\w+=|<script>", page.text)  # the policy would not let it run
    waiting, seen = re.findall(r'(?:href|src)="(/pages/[^"]+)"', page.text), {}
    assert waiting
    while waiting:
        part = waiting.pop()
        if part in seen:
            continue
        answer = await client.get(part)
        assert answer.status_code == 200, part
        seen[part] = answer
        if part.endswith(".js"):
            assert answer.headers["content-type"].startswith("text/javascript")
            assert not re.search(r"\.(inner|outer)HTML\s*\+?=|insertAdjacentHTML\(|document\.write\(", answer.text)  # names are text, never HTML
            waiting += [f"/pages/js/{name}" for name in re.findall(r'from "\./([\w.]+)"', answer.text)]
            waiting += re.findall(r'fetch\("(/pages/[^"]+)"', answer.text)
    named = set(re.findall(r'\sid="([\w-]+)"', page.text))
    used = {name for part, answer in seen.items() if part.endswith(".js") for name in re.findall(r'\$\("([\w-]+)"\)', answer.text)}
    assert used <= named, f"the scripts look for {used - named}"


@pytest.mark.parametrize("name", ["../main.py", "%2e%2e/main.py", "..%2fmain.py", "start.html", "ops.html", "js", "", "js/nothing.js", "C:/Windows/win.ini"])
async def test_nothing_but_the_parts_of_our_pages_can_be_fetched(client, name):
    answer = await client.get(f"/pages/{name}")
    assert answer.status_code == 404 and "code" in answer.json()["error"]


def test_no_live_map_outside_test_mode(monkeypatch):
    monkeypatch.setattr(settings, "eval_mode", False)
    paths = {route.path for route in create_app().routes if hasattr(route, "path")}
    assert "/ops" in paths and not [p for p in paths if p in ("/live", "/api/live/map") or p.startswith("/api/eval/")]
