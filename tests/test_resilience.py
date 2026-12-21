"""When something around us breaks: Redis gone, oversized or broken requests, crashes."""

import asyncio
import contextlib
import json
import logging
import socket
import time
import uuid
from urllib.parse import urlsplit

import httpx
import pytest
from sqlalchemy import text

from app.core import redis as redis_module
from app.core.config import settings
from app.core.db import close_db, get_engine, init_db, session_factory
from app.core.logging import JsonFormatter
from app.core.redis import close_redis, get_redis, init_redis
from app.dispatch.worker import reconcile_once
from app.main import app
from app.orders import service
from app.tracking.hub import hub
from tests.conftest import TABLES
from tests.helpers import actors, an_admin, auth, give, open_offers, pay, ping, place, ready_order, set_status


@pytest.fixture
async def without_redis(client, monkeypatch):
    """Call it to cut Redis off; it is back after the test."""
    monkeypatch.setattr(settings, "rate_limit_enabled", True)

    async def cut() -> None:
        await close_redis()
        init_redis("redis://127.0.0.1:1/0")  # nothing listens there
        redis_module._skip_until = 0.0

    yield cut
    await close_redis()
    init_redis()
    redis_module._skip_until = 0.0


async def test_orders_and_payments_keep_working_without_redis(client, without_redis):
    a = await actors(client, riders=1)
    cust, rest, rider = a["customers"][0], a["restaurants"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    assigned = await ready_order(client, cust, rest)
    await give(client, assigned, rider)
    await without_redis()

    order = await place(client, cust, rest)  # 201: the order is saved, so the customer must not see an error
    await pay(client, order)
    assert (await set_status(client, order, rest, "READY")).status_code == 200
    assert (await set_status(client, assigned, rider, "PICKED_UP")).status_code == 200
    seen = (await client.get(f"/api/orders/{assigned['id']}", headers=auth(cust))).json()
    assert seen["status"] == "PICKED_UP" and seen["rider_id"] == rider["id"] and seen["eta_minutes"]
    # What truly needs Redis says so clearly, and asks the client to come back.
    ping_url = f"/api/riders/{rider['id']}/location"
    for down in (
        await client.post(ping_url, json={"lat": 1, "lng": 1}, headers=auth(rider)),
        await client.get(f"/api/orders/{assigned['id']}/track", headers=auth(cust)),
        await client.get(f"/api/riders/{rider['id']}/stream", headers=auth(rider)),
    ):
        assert down.status_code == 503 and down.json()["error"]["code"] == "TEMPORARILY_UNAVAILABLE" and down.headers["Retry-After"]
    assert hub.connections == 0
    ready = await client.get("/readyz")
    assert ready.status_code == 503 and ready.json()["error"]["details"] == {"failing": ["redis"]}
    assert (await client.get("/healthz")).status_code == 200


async def test_the_app_starts_while_redis_is_away_and_dispatches_once_it_is_back(monkeypatch):
    real = urlsplit(settings.redis_url)
    init_redis()
    await get_redis().flushdb()
    await close_redis()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]  # nothing listens here until we start the relay below
    monkeypatch.setattr(settings, "redis_url", f"redis://127.0.0.1:{port}{real.path}")
    monkeypatch.setattr(settings, "worker_mode", "embedded")

    async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_reader, up_writer = await asyncio.open_connection(real.hostname, real.port)

        async def pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            with contextlib.suppress(OSError):
                while data := await source.read(65536):
                    sink.write(data)
                    await sink.drain()
            sink.close()

        await asyncio.gather(pump(reader, up_writer), pump(up_reader, writer))

    async with app.router.lifespan_context(app):
        async with get_engine().begin() as conn:
            await conn.execute(text(f"TRUNCATE {TABLES} CASCADE"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30) as c:
            a = await actors(c, riders=1)
            cust, rest, rider = a["customers"][0], a["restaurants"][0], a["riders"][0]
            order = await ready_order(c, cust, rest)  # placed, paid and cooked without Redis
            server = await asyncio.start_server(relay, "127.0.0.1", port)  # Redis is back
            try:
                await ping(c, rider, rest["lat"], rest["lng"])
                deadline = time.time() + 15
                while not (offers := await open_offers(c, rider)):
                    assert time.time() < deadline, "the worker did not come back to life"
                    await asyncio.sleep(0.1)
                assert offers[0]["order_id"] == order["id"]
            finally:
                server.close()
    redis_module._skip_until = 0.0


async def test_when_every_database_connection_is_busy_the_answer_is_a_503(client, monkeypatch):
    for name, value in {"db_pool_size": 1, "db_pool_timeout_seconds": 0.2}.items():
        monkeypatch.setattr(settings, name, value)
    a = await actors(client, riders=1)
    await close_db()
    init_db()
    async with session_factory()() as hog:
        await hog.execute(text("SELECT 1"))  # holds the only connection
        for path, who in (("/api/orders", a["customers"][0]), (f"/api/riders/{a['riders'][0]['id']}/stream", a["riders"][0])):
            busy = await client.get(path, headers=auth(who))
            assert busy.status_code == 503 and busy.json()["error"]["code"] == "TEMPORARILY_UNAVAILABLE"
    assert (await client.get("/api/orders", headers=auth(a["customers"][0]))).status_code == 200


async def test_an_order_whose_job_was_lost_is_found_again(client, monkeypatch):
    a = await actors(client, riders=1)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    await get_redis().flushdb()  # Redis lost everything, the queued job included
    monkeypatch.setattr(settings, "dispatch_retry_max_seconds", -5.0)  # no need to wait for the quiet period
    assert await reconcile_once() == 1
    assert await get_redis().xlen("dispatch:jobs") == 1
    assert await get_redis().exists(f"order:{order['id']}:track")


async def test_a_delivery_redis_never_heard_about_stops_the_tracking(client, monkeypatch):
    """The database says DELIVERED but the cache still says PICKED_UP: without a repair, everybody who is
    watching would keep following the rider."""
    a = await actors(client, riders=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    await give(client, order, rider)
    await set_status(client, order, rider, "PICKED_UP")
    await reconcile_once()
    stream = asyncio.create_task(client.get(f"/api/orders/{order['id']}/track", headers=auth(cust)))
    await asyncio.sleep(0.3)

    async def lost(*_: object) -> None:
        return None

    with monkeypatch.context() as outage:
        outage.setattr(service, "run_after_commit", lost)
        assert (await set_status(client, order, rider, "DELIVERED")).status_code == 200
    key = f"order:{order['id']}:track"
    assert json.loads(await get_redis().get(key))["status"] == "PICKED_UP"
    await reconcile_once()
    assert json.loads(await get_redis().get(key))["status"] == "DELIVERED"
    events = [json.loads(x[6:]) for x in (await asyncio.wait_for(stream, timeout=5)).text.splitlines() if x.startswith("data: ")]
    assert events[-1]["status"] == "DELIVERED" and events[-1]["rider"] is None


async def test_a_stream_that_missed_an_event_catches_up_by_itself(client, monkeypatch):
    monkeypatch.setattr("app.orders.router.HEARTBEAT_SECONDS", 0.2)
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    stream = asyncio.create_task(client.get(f"/api/orders/{order['id']}/track", headers=auth(a["customers"][0])))
    await asyncio.sleep(0.3)

    async def dropped(*_: object, **__: object) -> None:
        return None

    monkeypatch.setattr(service, "publish_order_event", dropped)  # the cache is right, the message got lost
    await set_status(client, order, a["restaurants"][0], "CANCELLED")
    text_seen = (await asyncio.wait_for(stream, timeout=5)).text
    assert '"status":"CANCELLED"' in text_seen


async def test_a_stream_ends_even_if_the_message_and_the_cached_order_are_both_gone(client, monkeypatch):
    """Pub/sub lost the delivery and the cache lost the order: only the database still knows. Such a stream once sent
    heartbeats for ever, while a new connection got the right answer."""
    monkeypatch.setattr("app.orders.router.HEARTBEAT_SECONDS", 0.2)
    a = await actors(client, riders=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    await give(client, order, rider)
    await set_status(client, order, rider, "PICKED_UP")
    watching = [asyncio.create_task(client.get(f"/api/orders/{order['id']}/track", headers=auth(who))) for who in (cust, rider)]
    await asyncio.sleep(0.3)

    async def lost(*_: object) -> None:
        return None

    with monkeypatch.context() as outage:
        outage.setattr(service, "run_after_commit", lost)
        assert (await set_status(client, order, rider, "DELIVERED")).status_code == 200
        await get_redis().delete(f"order:{order['id']}:track")
        await reconcile_once()
    for stream in watching:
        last = [line for line in (await asyncio.wait_for(stream, timeout=3)).text.splitlines() if line.startswith("data: ")][-1]
        event = json.loads(last[6:])
        assert event["type"] == "snapshot" and event["status"] == "DELIVERED" and event["rider"] is None


async def test_oversized_bodies_are_refused(client):
    huge = b'{"id": "' + b"x" * settings.max_body_bytes + b'"}'
    for path in ("/api/payments/webhook", "/api/auth/login"):
        r = await client.post(path, content=huge, headers={"Content-Type": "application/json"})
        assert r.status_code == 413 and r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"

        async def chunks():  # no Content-Length to look at
            for start in range(0, len(huge), 100_000):
                yield huge[start : start + 100_000]

        assert (await client.post(path, content=chunks(), headers={"Content-Type": "application/json"})).status_code == 413


async def test_a_crash_is_a_clean_500_whose_id_is_in_the_log(client, monkeypatch, caplog):
    async def boom(*_, **__):
        raise RuntimeError("something nobody expected")

    monkeypatch.setattr(service, "get_order_for", boom)
    lines: list[dict] = []
    handler = logging.Handler()
    handler.setFormatter(JsonFormatter())
    handler.emit = lambda record: lines.append(json.loads(handler.format(record)))
    logging.getLogger("tomato.request").addHandler(handler)
    try:
        r = await client.get(f"/api/orders/{uuid.uuid4()}", headers={**auth(an_admin()), "Origin": "https://app.example"})
    finally:
        logging.getLogger("tomato.request").removeHandler(handler)
    error = r.json()["error"]
    assert r.status_code == 500 and error["code"] == "INTERNAL_ERROR" and "nobody expected" not in r.text
    assert r.headers["X-Request-ID"] == error["request_id"] and r.headers["access-control-allow-origin"] == "*"
    crash = next(line for line in lines if "exc" in line)
    assert crash["request_id"] == error["request_id"] and "nobody expected" in crash["exc"]


async def test_strange_request_ids_are_replaced_and_good_ones_kept(client):
    kept = await client.get("/healthz", headers={"X-Request-ID": "trace-123"})
    assert kept.headers["X-Request-ID"] == "trace-123"
    for strange in (b"\xff\xfe", b"a b", b"x" * 500):
        r = await client.get("/healthz", headers={b"X-Request-ID": strange})
        assert r.status_code == 200 and len(r.headers["X-Request-ID"]) == 32


async def test_ops_can_take_an_order_back_from_a_rider_who_vanished(client):
    a = await actors(client, riders=2)
    rest, cust, (gone, backup) = a["restaurants"][0], a["customers"][0], a["riders"]
    await ping(client, gone, rest["lat"], rest["lng"])
    await ping(client, backup, rest["lat"] + 0.01, rest["lng"])
    order = await ready_order(client, cust, rest)
    url = f"/api/ops/orders/{order['id']}/take-back"
    assert (await client.post(url, headers=auth(an_admin()))).status_code == 409  # nobody has it yet
    await give(client, order, gone)
    assert (await client.post(url, headers=auth(rest))).status_code == 403
    back = await client.post(url, json={"reason": "phone is dead"}, headers=auth(an_admin()))
    assert back.status_code == 200 and back.json()["rider_id"] is None and back.json()["status"] == "READY"
    assert (await client.get(f"/api/riders/{gone['id']}", headers=auth(gone))).json()["active_orders"] == 0
    await give(client, order, backup)  # not offered to the first rider again, although they are nearer
    assert (await set_status(client, order, gone, "PICKED_UP")).status_code == 403
    assert (await client.post(url, headers=auth(an_admin()))).status_code == 200
    assert (await set_status(client, order, backup, "PICKED_UP")).status_code == 403
