"""When something around us breaks: Redis gone, oversized or broken requests, crashes."""

import asyncio
import contextlib
import json
import logging
import random
import socket
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.core import after, db
from app.core import redis as redis_module
from app.core.config import settings
from app.core.db import any_of, close_db, get_engine, init_db, session_factory
from app.core.logging import JsonFormatter
from app.core.middleware import RequestContextMiddleware
from app.core.redis import close_redis, get_redis, init_redis
from app.dispatch import worker
from app.dispatch.worker import reconcile_once
from app.main import app
from app.models import Rider
from app.orders import service
from app.tracking.hub import RealtimeHub, hub
from tests.conftest import EMPTY_ALL
from tests.helpers import actors, an_admin, auth, give, keyed, open_offers, pay, ping, place, ready_order, set_status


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


class Relay:
    """Stands between the app and the real Redis, so that Redis can go away and come back, with all it knew."""

    def __init__(self) -> None:
        self._real = urlsplit(settings.redis_url)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self._port = probe.getsockname()[1]  # nothing listens here until up()
        self.url = f"redis://127.0.0.1:{self._port}{self._real.path}"
        self._server: asyncio.Server | None = None
        self._writers: set[asyncio.StreamWriter] = set()

    async def up(self) -> None:
        self._server = await asyncio.start_server(self._connect, "127.0.0.1", self._port)

    def down(self) -> None:
        if self._server:
            self._server.close()
        for writer in self._writers:
            writer.close()
        self._server, self._writers = None, set()

    async def _connect(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_reader, up_writer = await asyncio.open_connection(self._real.hostname, self._real.port)
        self._writers |= {writer, up_writer}
        await asyncio.gather(self._pump(reader, up_writer), self._pump(up_reader, writer))

    @staticmethod
    async def _pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError):
            while data := await source.read(65536):
                sink.write(data)
                await sink.drain()
        sink.close()


@pytest.fixture
async def relay(monkeypatch):
    init_redis()
    await get_redis().flushdb()
    await close_redis()
    between = Relay()
    monkeypatch.setattr(settings, "redis_url", between.url)
    monkeypatch.setattr(settings, "worker_mode", "embedded")
    yield between
    between.down()
    redis_module._skip_until = 0.0


@contextlib.asynccontextmanager
async def the_whole_app() -> AsyncIterator[httpx.AsyncClient]:
    """The API with its dispatch worker, from start to stop."""
    async with app.router.lifespan_context(app):
        async with get_engine().begin() as conn:
            await conn.execute(EMPTY_ALL)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=30) as c:
            yield c


async def offered_orders(c: httpx.AsyncClient, riders: list[dict], count: int, within: float) -> set[str]:
    deadline = time.time() + within
    while len(found := {o["order_id"] for rider in riders for o in await open_offers(c, rider)}) < count:
        assert time.time() < deadline, f"only {len(found)} of {count} orders were offered within {within} s"
        await asyncio.sleep(0.1)
    return found


async def test_the_app_starts_while_redis_is_away_and_dispatches_once_it_is_back(relay):
    async with the_whole_app() as c:
        a = await actors(c, riders=1)
        cust, rest, rider = a["customers"][0], a["restaurants"][0], a["riders"][0]
        order = await ready_order(c, cust, rest)  # placed, paid and cooked without Redis
        await relay.up()
        await ping(c, rider, rest["lat"], rest["lng"])
        assert await offered_orders(c, [rider], 1, within=15) == {order["id"]}


async def test_the_app_stops_even_when_a_cancel_gets_lost():
    """On Python 3.11 that happens when it arrives together with the answer to a Redis command, and then the app stood still
    for ever instead of stopping. Here the listener is deaf to the first one."""

    class Deaf:

        def pubsub(self) -> "Deaf":
            return self

        async def psubscribe(self, _: str) -> None:
            pass

        async def aclose(self) -> None:
            pass

        async def listen(self) -> AsyncIterator[dict]:
            yield {"type": "psubscribe"}
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(3600)
            await asyncio.sleep(3600)

    listener = RealtimeHub()
    await listener.start(Deaf())
    await asyncio.sleep(0)
    stopping = asyncio.create_task(listener.stop())
    await asyncio.wait([stopping], timeout=5)
    assert stopping.done()


async def test_orders_that_became_ready_while_redis_was_away_are_offered_once_it_is_back(relay):
    """Their jobs never reached the queue. The riders were online all along and nobody pings again, so nothing but the
    READY orders in Postgres says that something is missing. Each of them is still searched for only once."""
    await relay.up()
    async with the_whole_app() as c:
        a = await actors(c, riders=3)
        cust, rest, riders = a["customers"][0], a["restaurants"][0], a["riders"]
        for rider in riders:
            await ping(c, rider, rest["lat"], rest["lng"])
        before = await ready_order(c, cust, rest)
        await offered_orders(c, riders, 1, within=5)
        relay.down()
        meanwhile = [await ready_order(c, cust, rest) for _ in range(3)]
        await relay.up()
        assert await offered_orders(c, riders, 4, within=15) == {o["id"] for o in [before, *meanwhile]}
        async with session_factory()() as s:
            assert list(await s.scalars(text("SELECT dispatch_attempts FROM orders"))) == [1] * 4


@pytest.fixture
async def one_connection():
    """A pool with a single connection in it, like the app's."""
    engine = db._create_engine(1, "tomato-test", None)
    yield engine
    await engine.dispose()


async def test_whoever_waits_longest_gets_the_next_database_connection(one_connection):
    """And not somebody who asks in the moment it comes back. Some requests were overtaken for 10 seconds, and then told
    that we are busy."""
    served = []

    async def ask(name: str) -> None:
        async with one_connection.connect():
            served.append(name)

    async with one_connection.connect():
        waiting = []
        for name in ("first", "second"):
            waiting.append(asyncio.create_task(ask(name)))
            await asyncio.sleep(0.01)
    await ask("newcomer")  # before anybody else has had time to do anything
    await asyncio.gather(*waiting)
    assert served == ["first", "second", "newcomer"]


async def test_no_database_connection_is_lost_when_somebody_gives_up_waiting():
    line = db.FirstComeFirstServed(1)
    gone, in_that_moment, patient = [asyncio.create_task(line.get()) for _ in range(3)]
    await asyncio.sleep(0)
    gone.cancel()
    line.put_nowait("the connection")
    in_that_moment.cancel()  # it was handed the connection, and has not even woken up
    assert await asyncio.wait_for(patient, 1) == "the connection"
    assert gone.cancelled() and in_that_moment.cancelled()
    line.put_nowait("the connection")
    assert line.qsize() == 1 and await line.get() == "the connection"


async def test_whoever_gives_up_waiting_for_a_database_connection_leaves_the_line(monkeypatch):
    """They stayed in it until the next connection came back. In an outage that is never, and the line only got longer."""
    monkeypatch.setattr(settings, "db_pool_timeout_seconds", 0.2)
    engine = db._create_engine(1, "tomato-test", None)

    async def ask() -> None:
        async with engine.connect():
            pass

    async with engine.connect():
        asking = [asyncio.create_task(ask()) for _ in range(100)]
        await asyncio.sleep(0.05)
        line = engine.sync_engine.pool._pool._queue._line
        assert len(line) == 100
        for one in asking[:50]:
            one.cancel()
        ends = await asyncio.gather(*asking, return_exceptions=True)  # the others wait until their time is up
        assert [type(end) for end in ends] == [asyncio.CancelledError] * 50 + [PoolTimeoutError] * 50
        assert len(line) == 0
    await ask()  # the connection is there for the next one
    await engine.dispose()


async def test_those_who_stay_in_the_line_keep_their_places():
    line = db.FirstComeFirstServed(1)
    served = []

    async def wait(name: str) -> None:
        await line.get()
        served.append(name)

    waiting = [asyncio.create_task(wait(name)) for name in "abcde"]
    await asyncio.sleep(0)
    waiting[1].cancel()
    waiting[3].cancel()
    await asyncio.sleep(0)
    for _ in range(3):
        line.put_nowait("a connection")
    await asyncio.gather(*waiting, return_exceptions=True)
    assert served == ["a", "c", "e"] and line.empty()


async def test_no_connection_gets_lost_or_doubled_in_a_crowd_that_comes_and_goes():
    line, chance, in_use = db.FirstComeFirstServed(3), random.Random(1), Counter()
    for connection in "xyz":
        line.put_nowait(connection)

    async def customer() -> None:
        for _ in range(40):
            try:
                async with asyncio.timeout(chance.uniform(0, 0.004)):
                    connection = await line.get()
            except TimeoutError:
                continue
            in_use[connection] += 1
            assert in_use[connection] == 1
            await asyncio.sleep(chance.uniform(0, 0.001))
            in_use[connection] -= 1
            line.put_nowait(connection)

    await asyncio.gather(*(customer() for _ in range(40)))
    assert sorted(line.get_nowait() for _ in range(3)) == ["x", "y", "z"] and line.empty() and not line._line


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
        # Busy is not broken: a load balancer would take us out, and send our customers to the next busy server.
        assert (await client.get("/readyz")).status_code == 200
    assert (await client.get("/api/orders", headers=auth(a["customers"][0]))).status_code == 200


async def test_a_list_of_ids_may_be_as_long_as_it_likes(client):
    """With a parameter for each of them, 32,767 were the most, and one more rider online would have been the end of the map."""
    rider = uuid.UUID((await actors(client, riders=1))["riders"][0]["id"])
    async with session_factory()() as session:
        found = await session.scalars(select(Rider.id).where(Rider.id == any_of([*(uuid.uuid4() for _ in range(40_000)), rider])))
        assert found.all() == [rider]


async def test_a_list_of_ids_is_quick_however_old_the_plan_is(client):
    """Postgres keeps the plan of a statement that it has seen a few times. One made while there were no riders yet compared
    all with all later on: 2.6 s for 3,000 of them, and more than 12 s for 10,000."""
    ids = [uuid.uuid4() for _ in range(3000)]
    async with session_factory()() as session:  # (nothing is committed)
        await session.execute(text("ANALYZE riders"))  # as the autovacuum does now and then. It finds nobody
        for _ in range(8):
            assert not (await session.scalars(select(Rider.id).where(Rider.id == any_of(ids[:100])))).all()
        for row in ("users (id, role, name) SELECT unnest(CAST(:ids AS uuid[])), 'rider', 'r'", "riders (id, name) SELECT unnest(CAST(:ids AS uuid[])), 'r'"):
            await session.execute(text(f"INSERT INTO {row}"), {"ids": ids})
        started = time.perf_counter()
        assert len((await session.scalars(select(Rider.id).where(Rider.id == any_of(ids)))).all()) == 3000
        assert time.perf_counter() - started < 0.5


async def test_a_connection_that_breaks_in_the_middle_of_a_statement_is_a_503(client):
    """Postgres restarts while it is working for us. Riders asking for offers got a 500 then, and some of the others too:
    cleaning up after the broken connection failed as well, with an error that nobody knew."""
    a = await actors(client, riders=1)
    cust, rest, rider = a["customers"][0], a["restaurants"][0], a["riders"][0]
    body = {"restaurant_id": rest["id"], "items": [{"name": "Dosa", "price": 60}]}

    def ask() -> list:
        return [
            client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider)),
            client.get("/api/orders", headers=auth(cust)),
            client.get(f"/api/orders/{uuid.uuid4()}", headers=auth(cust)),
            client.post("/api/orders", headers=keyed(cust), json=body),
        ]

    waiting = "FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
    for _ in range(2):  # with statements that are new to the connection, and with ones it knows
        async with session_factory()() as somebody, db.worker_read_session_factory()() as watching:
            await somebody.execute(text("LOCK TABLE orders IN ACCESS EXCLUSIVE MODE"))  # every other statement about orders waits
            asked = [asyncio.create_task(call) for call in ask()]
            for _ in range(500):
                if await watching.scalar(text(f"SELECT count(*) {waiting}")) == len(asked):
                    break
                await asyncio.sleep(0.02)
            await watching.execute(text(f"SELECT pg_terminate_backend(pid) {waiting}"))
            for answer in await asyncio.wait_for(asyncio.gather(*asked), timeout=10):
                assert answer.status_code == 503 and answer.headers["Retry-After"], (answer.request.url.path, answer.text)
                assert answer.json()["error"]["code"] == "TEMPORARILY_UNAVAILABLE"
        assert [r.status_code for r in await asyncio.gather(*ask())] == [200, 200, 404, 201]  # and on it goes


@pytest.mark.parametrize("factory", ["session_factory", "read_session_factory", "worker_session_factory", "worker_read_session_factory"])
def test_whichever_connection_a_new_process_needs_first_is_there(factory):
    """In a process of its own: here, something has long connected already. One of them once was a NameError."""
    code = f"from app.core import db; db.{factory}()"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=False)
    assert done.returncode == 0, done.stderr


async def test_an_order_whose_job_was_lost_is_found_again(client, monkeypatch):
    a = await actors(client, riders=1)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    await get_redis().flushdb()  # Redis lost everything, the queued job included
    assert await reconcile_once() == 0  # a moment ago it became READY: its job may still be on its way
    monkeypatch.setattr(worker, "LOST_AFTER_SECONDS", 0.0)  # no need to wait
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


@pytest.mark.parametrize(
    "path, status, ms, level",
    [
        ("/api/orders", 201, 1000, "INFO"), ("/api/orders", 201, 1001, "WARNING"), ("/api/orders", 404, 5, "INFO"), ("/api/orders", 500, 5, "WARNING"),
        ("/api/riders/1/location", 200, 5, None), ("/api/riders/1/location", 200, 1001, "WARNING"), ("/api/riders/1/location", 503, 5, "WARNING"),
        ("/api/orders/1/track", 200, 600_000, "INFO"),
    ],
)  # fmt: skip
def test_the_log_points_out_what_failed_or_took_too_long(caplog, path, status, ms, level):
    """Pings come every few seconds from every rider, so the good ones are left out. A live stream is long, not slow."""
    caplog.set_level(logging.INFO, logger="tomato.request")
    RequestContextMiddleware._log({"method": "GET", "path": path}, status, ms)
    assert [record.levelname for record in caplog.records] == ([level] if level else [])


async def test_nobody_waits_for_redis_again_while_it_is_known_to_be_away(monkeypatch):
    """The first request found out, which took seconds. The next ones must not find out for themselves."""
    tried = []

    async def step() -> None:
        tried.append(1)

    for away, expected in ((True, 0), (False, 2)):
        monkeypatch.setattr(after, "redis_is_away", lambda away=away: away)
        await after.run_after_commit("a test", [step, step])
        assert len(tried) == expected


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
    assert (await client.post(url, json={"rider_id": gone["id"]}, headers=auth(an_admin()))).status_code == 409  # nobody has it yet
    await give(client, order, gone)
    assert (await client.post(url, headers=auth(rest))).status_code == 403
    back = await client.post(url, json={"rider_id": gone["id"], "reason": "phone is dead"}, headers=auth(an_admin()))
    assert back.status_code == 200 and back.json()["rider_id"] is None and back.json()["status"] == "READY"
    assert (await client.get(f"/api/riders/{gone['id']}", headers=auth(gone))).json()["active_orders"] == 0
    await give(client, order, backup)  # not offered to the first rider again, although they are nearer
    assert (await set_status(client, order, gone, "PICKED_UP")).status_code == 403
    assert (await client.post(url, json={"rider_id": backup["id"]}, headers=auth(an_admin()))).status_code == 200
    assert (await set_status(client, order, backup, "PICKED_UP")).status_code == 403
    history = (await client.get(f"/api/orders/{order['id']}/events", headers=auth(an_admin()))).json()["events"]
    assert [event["data"] for event in history if event["type"] == "rider_released"] == [
        {"rider_id": gone["id"], "reason": "phone is dead"}, {"rider_id": backup["id"], "reason": "taken back by ops"},
    ]  # fmt: skip
