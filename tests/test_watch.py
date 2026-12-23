"""Somebody hears about it when something is wrong, once, and hears when it is over."""

import asyncio
import os
import time

import httpx
import pytest

from app.core import keys, metrics
from app.core.config import settings
from app.core.redis import get_redis
from app.dispatch import queue
from app.dispatch.worker import consumer_name
from app.ops.health import Problem, find_problems, ready
from app.watch import LOOKS_BEFORE_OVER, REPEAT_SECONDS, Alarms, Watch, payload
from tests.helpers import actors, an_admin, auth, ready_order, sql

DOWN = Problem("API_DOWN", "gone")


async def a_worker_asks_for_jobs() -> None:
    await queue.ensure_group(get_redis())
    await queue.read_jobs(get_redis(), "a-worker", 1, block_ms=1)


async def codes() -> set[str]:
    return {problem.code for problem in await find_problems()}


async def test_an_update_goes_on_only_when_the_new_dispatch_worker_works_as_well(client, monkeypatch):
    """The API of a new version may answer while its worker crashes again and again, and then no order gets a rider."""
    monkeypatch.setattr(settings, "worker_mode", "embedded")
    await a_worker_asks_for_jobs()  # somewhere else: the old version is still running
    assert not await ready(client)
    await queue.read_jobs(get_redis(), consumer_name(), 1, block_ms=1)
    assert await ready(client)

    async def redis_is_away() -> None:
        raise ConnectionError

    monkeypatch.setattr(get_redis(), "ping", redis_is_away)
    assert not await ready(client)


class Phone:
    """The API and the alert receiver, as the watchdog sees them."""

    def __init__(self) -> None:
        self.alerts, self.heartbeats, self.api_up, self.receiver_up = [], 0, True, True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "alerts.test":
            if self.receiver_up:
                self.alerts.append(request.content.decode())
            return httpx.Response(200 if self.receiver_up else 503)
        if request.url.host == "heartbeat.test":
            self.heartbeats += 1
            return httpx.Response(200)
        return httpx.Response(200 if self.api_up else 502)


@pytest.fixture
async def watched(client, monkeypatch):
    monkeypatch.setattr(settings, "alert_url", "https://alerts.test/topic")
    monkeypatch.setattr(settings, "heartbeat_url", "https://heartbeat.test/ping")
    await a_worker_asks_for_jobs()
    phone = Phone()
    async with httpx.AsyncClient(transport=httpx.MockTransport(phone)) as http:
        yield phone, Watch(http)


async def test_nothing_is_wrong_on_a_healthy_system(client):
    assert "NO_WORKER" in await codes()
    await a_worker_asks_for_jobs()
    assert await codes() == set()
    r = await client.get("/api/ops/health", headers=auth(an_admin()))
    assert r.json() == {"ok": True, "problems": []}


async def test_one_message_when_it_breaks_and_one_when_it_is_over(watched):
    phone, watch = watched
    await watch.look()
    assert phone.alerts == [] and phone.heartbeats == 1
    phone.api_up = False
    await watch.look()
    assert phone.alerts == []  # it may be a restart
    for _ in range(3):
        await watch.look()
    assert len(phone.alerts) == 1 and "API_DOWN" in phone.alerts[0]
    assert phone.heartbeats == 1  # whoever counts these notices too
    phone.api_up = True
    for _ in range(LOOKS_BEFORE_OVER):
        assert len(phone.alerts) == 1  # it has to stay away for a while
        await watch.look()
    assert len(phone.alerts) == 2 and phone.alerts[1] == "OK again: API_DOWN" and phone.heartbeats == 1 + LOOKS_BEFORE_OVER


async def test_a_problem_that_comes_and_goes_is_one_message(watched):
    phone, watch = watched
    for look in range(60):  # half an hour: two looks bad, one good
        phone.api_up = look % 3 == 2
        await watch.look()
    assert len(phone.alerts) == 1 and "API_DOWN" in phone.alerts[0]


async def test_an_alert_that_did_not_arrive_is_sent_again(watched):
    phone, watch = watched
    phone.api_up = phone.receiver_up = False
    for _ in range(3):
        await watch.look()
    phone.receiver_up = True
    await watch.look()
    assert len(phone.alerts) == 1


def test_a_lasting_problem_is_repeated_only_every_six_hours():
    alarms, sent = Alarms(), []
    for now in range(0, 3 * REPEAT_SECONDS, 30):
        news, over = alarms.due([DOWN], now)
        alarms.sent(news, over, now)
        sent += [now] * len(news)
    assert sent == [30, 30 + REPEAT_SECONDS, 30 + 2 * REPEAT_SECONDS]


async def test_a_broken_rule_is_told_at_once(watched):
    phone, watch = watched
    await sql("INSERT INTO users (id, role, name) VALUES (gen_random_uuid(), 'rider', 'R')")
    await sql("INSERT INTO riders (id, name, capacity, active_orders) SELECT id, name, 2, 1 FROM users")
    await watch.look()
    assert len(phone.alerts) == 1 and "RULE_BROKEN: riders with a wrong load: 1" in phone.alerts[0]


async def test_server_errors_are_noticed(watched):
    _, watch = watched
    for number, status in ((1000, 200), (3, 500)):
        for _ in range(number):
            metrics.observe("GET", "/x", status, 5, stream=False)
    await metrics.flush(get_redis())
    assert await watch.errors() == []  # what was before the first look is not news
    for number, status in ((100, 200), (6, 503)):
        for _ in range(number):
            metrics.observe("GET", "/x", status, 5, stream=False)
    await metrics.flush(get_redis())
    assert [p.code for p in await watch.errors()] == ["SERVER_ERRORS"]
    assert await watch.errors() == []


async def test_orders_without_a_rider_count_unless_they_are_left_over_tests(client):
    await a_worker_asks_for_jobs()
    a = await actors(client, riders=0)
    await ready_order(client, a["customers"][0], a["restaurants"][0])
    await sql("UPDATE orders SET ready_at = now() - interval '11 minutes', fleet = 'a-test-run'")
    await get_redis().delete(keys.DISPATCH_QUEUED)
    assert await codes() == set()
    await sql("UPDATE orders SET fleet = NULL")
    assert await codes() == {"ORDERS_STUCK"}


async def test_a_long_wait_for_a_worker_is_noticed(client):
    await a_worker_asks_for_jobs()
    await get_redis().zadd(keys.DISPATCH_QUEUED, {"an-order": time.time() - 60})
    assert await codes() == {"DISPATCH_SLOW"}


async def test_backups_have_to_be_fresh_and_tried_out(client, tmp_path, monkeypatch):
    await a_worker_asks_for_jobs()
    monkeypatch.setattr(settings, "backup_dir", str(tmp_path))
    monkeypatch.setattr(settings, "backup_upload_url", "https://storage.test/backups?sig=x")
    assert await codes() >= {"BACKUP_OLD", "RESTORE_UNTESTED", "BACKUP_NOT_COPIED"}
    for name in ("last-backup", "last-restore-test", "last-upload"):
        (tmp_path / name).touch()
    assert not await codes() & {"BACKUP_OLD", "RESTORE_UNTESTED", "BACKUP_NOT_COPIED"}
    os.utime(tmp_path / "last-backup", (time.time() - 5 * 3600,) * 2)
    assert "BACKUP_OLD" in await codes()


async def test_metrics_for_the_monitoring_and_nobody_else(client, monkeypatch):
    monkeypatch.setattr(settings, "metrics_token", "a-token-for-prometheus")
    a = await actors(client, riders=1)
    for _ in range(3):
        await client.get(f"/api/riders/{a['riders'][0]['id']}/offers", headers=auth(a["riders"][0]))
    await client.request("MADEUP", "/no/such/place")
    await metrics.flush(get_redis())
    assert (await client.get("/metrics")).status_code == 401
    assert (await client.get("/metrics", headers=auth(a["riders"][0]))).status_code == 403
    assert (await client.get("/metrics", headers=auth(an_admin()))).status_code == 200
    page = (await client.get("/metrics", headers={"Authorization": "Bearer a-token-for-prometheus"})).text
    route = 'method="GET",route="/api/riders/{rider_id}/offers"'
    assert f'tomato_http_requests_total{{{route},status="200"}} 3' in page
    assert f'tomato_http_request_duration_seconds_count{{{route}}} 3' in page
    assert f'tomato_http_request_duration_seconds_bucket{{{route},le="+Inf"}} 3' in page
    assert 'method="other",route="(none)",status="404"' in page
    assert a["riders"][0]["id"] not in page


async def test_counting_goes_on_while_redis_is_away(client):
    await metrics.flush(get_redis())

    class Away:
        def pipeline(self, **_):
            raise ConnectionError

    metrics.observe("GET", "/y", 200, 5, stream=False)
    with pytest.raises(ConnectionError):
        await metrics.flush(Away())
    await asyncio.gather(metrics.flush(get_redis()), metrics.flush(get_redis()))
    assert int(await get_redis().hget(keys.HTTP_COUNTS, "requests|GET|/y|200")) >= 1


def test_every_receiver_gets_its_own_format():
    assert payload("https://discord.com/api/webhooks/1/x", "hi") == {"json": {"content": "hi"}}
    assert payload("https://hooks.slack.com/services/x", "hi") == {"json": {"text": "hi"}}
    assert payload("https://ntfy.sh/topic", "hi")["content"] == b"hi"
    assert payload("https://discord.com.evil.test/x", "hi")["content"] == b"hi"
