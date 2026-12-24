"""Live tracking (SSE) and the ETA model."""

import asyncio
import json
import signal
import time
import uuid
from types import SimpleNamespace

import pytest

from app.core import keys
from app.core.db import session_factory
from app.core.redis import get_redis
from app.core.security import create_token, decode_token
from app.dispatch import worker
from app.dispatch.engine import dispatch_order
from app.dispatch.worker import expire_offers, presence_once
from app.orders import service
from app.riders import locations
from app.tracking.eta import compute_eta
from app.tracking.hub import RealtimeHub, hub, streams_end_when_told_to_stop
from app.tracking.state import get_rider_location, publish_rider_event
from tests.helpers import (
    actors,
    auth,
    give,
    pay,
    ping,
    place,
    put_restaurant_at,
    ready_order,
    send_webhook,
    set_status,
    sql,
    webhook_body,
)


def events_of(body: str) -> list[dict]:
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]


async def test_stream_delivers_snapshot_status_location_and_a_falling_eta(client):
    a = await actors(client, riders=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    result = await dispatch_order(uuid.UUID(order["id"]))

    stream = asyncio.create_task(client.get(f"/api/orders/{order['id']}/track", headers=auth(cust)))
    await asyncio.sleep(0.3)
    assert (await client.post(f"/api/riders/{rider['id']}/offers/{result.offer_id}/accept", headers=auth(rider))).status_code == 200
    assert (await set_status(client, order, rider, "PICKED_UP")).status_code == 200
    for step in range(1, 5):
        frac = step / 5
        await ping(client, rider, rest["lat"] + (cust["lat"] - rest["lat"]) * frac, rest["lng"] + (cust["lng"] - rest["lng"]) * frac)
    assert (await set_status(client, order, rider, "DELIVERED")).status_code == 200

    response = await asyncio.wait_for(stream, timeout=10)
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
    events = events_of(response.text)
    kinds = [e["type"] for e in events]
    assert kinds[0] == "snapshot" and "assigned" in kinds
    locations = [e for e in events if e["type"] == "location"]
    assert len(locations) == 4
    assert all(e["rider"]["id"] == rider["id"] and e["location"]["lat"] for e in locations)
    etas = [e["eta_seconds"] for e in locations]
    assert etas == sorted(etas, reverse=True) and etas[0] > etas[-1] > 0
    assert events[-1]["status"] == "DELIVERED" and events[-1]["eta_seconds"] == 0


async def test_stream_accepts_query_token_and_checks_ownership(client):
    a = await actors(client, customers=2)
    owner, stranger = a["customers"]
    order = await ready_order(client, owner, a["restaurants"][0])
    denied = await client.get(f"/api/orders/{order['id']}/track", headers=auth(stranger))
    assert denied.status_code == 403
    for path in ("/track", ""):  # a stream, which takes the token in the address too, and an ordinary request
        nobody = await client.get(f"/api/orders/{order['id']}{path}")
        assert nobody.status_code == 401 and nobody.json()["error"]["code"] == "AUTH_REQUIRED"
    await set_status(client, order, a["restaurants"][0], "CANCELLED")
    ok = await client.get(f"/api/orders/{order['id']}/track?token={owner['token']}")
    assert ok.status_code == 200 and events_of(ok.text)[0]["status"] == "CANCELLED"


async def test_eta_counts_the_riders_other_order_and_is_the_same_everywhere(client):
    a = await actors(client, riders=1, restaurants=2, customers=2)
    (here, south), (first, second), rider = a["restaurants"], a["customers"], a["riders"][0]
    await put_restaurant_at(here, 12.970, 77.59)
    await put_restaurant_at(south, 12.961, 77.59)
    await ping(client, rider, 12.970, 77.59)
    one = await ready_order(client, first, here, drop=(13.015, 77.59))  # 5 km north
    await give(client, one, rider)
    await set_status(client, one, rider, "PICKED_UP")

    async def eta(order: dict, customer: dict) -> int:
        return (await client.get(f"/api/orders/{order['id']}", headers=auth(customer))).json()["eta_seconds"]

    before = await eta(one, first)
    two = await ready_order(client, second, south, drop=(12.952, 77.59))  # the other way
    await give(client, two, rider)
    # The second customer waits for the 5 km trip north and back; the first one is not affected.
    assert 40 * 60 < await eta(two, second) < 55 * 60
    assert abs(await eta(one, first) - before) <= 1

    stream = asyncio.create_task(client.get(f"/api/orders/{two['id']}/track", headers=auth(second)))
    await asyncio.sleep(0.3)
    await ping(client, rider, 12.975, 77.59)
    read = await eta(two, second)
    await set_status(client, two, here, "CANCELLED")
    await set_status(client, two, south, "CANCELLED")
    events = events_of((await asyncio.wait_for(stream, timeout=10)).text)
    live = [e["eta_seconds"] for e in events if e["type"] == "location"]
    assert len(live) == 1 and abs(live[0] - read) <= 1  # reading the order and watching it agree


async def test_a_change_between_reading_the_order_and_listening_is_not_missed(client, monkeypatch):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    order = await place(client, cust, rest)
    real = service.get_order_for

    async def read_then_cancelled(*args):
        found = await real(*args)
        await set_status(client, order, cust, "CANCELLED")  # happens after the read, before we listen
        return found

    monkeypatch.setattr(service, "get_order_for", read_then_cancelled)
    response = await asyncio.wait_for(client.get(f"/api/orders/{order['id']}/track", headers=auth(cust)), timeout=5)
    assert events_of(response.text)[0]["status"] == "CANCELLED"


async def test_rider_stream_starts_with_the_offers_already_open(client):
    a = await actors(client, riders=1)
    rest, cust, rider = a["restaurants"][0], a["customers"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    offered = await dispatch_order(uuid.UUID(order["id"]))
    lines: list[str] = []

    async def connected_after(n: int):  # stop the endless stream once we have seen enough
        return len(lines) >= n

    from app.riders.router import rider_stream

    async with session_factory()() as session:
        request = SimpleNamespace(is_disconnected=lambda: connected_after(2))
        response = await rider_stream(uuid.UUID(rider["id"]), request, decode_token(rider["token"]), session)
        async for chunk in response.body_iterator:
            lines.append(chunk)
    first = events_of("".join(lines))[0]
    assert first["type"] == "connected" and [o["offer_id"] for o in first["offers"]] == [str(offered.offer_id)]


async def test_a_rider_hears_of_an_offer_even_when_the_message_about_it_got_lost(client, monkeypatch):
    """Pub/sub promises nothing: whatever is published while the subscription is being renewed is gone. The offer still has
    some of its 30 s left when the feed has been quiet for a while and looks for itself."""
    monkeypatch.setattr("app.riders.router.ALIVE_EVERY_SECONDS", 0.3)
    a = await actors(client, riders=1, customers=2)
    rest, rider = a["restaurants"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    feed = asyncio.create_task(client.get(f"/api/riders/{rider['id']}/stream", headers=auth(rider)))
    await until(lambda: hub.connections == 1)
    alive = keys.streams_alive(uuid.UUID(rider["id"]))
    ((_, opened_at),) = await get_redis().zrange(alive, 0, -1, withscores=True)
    heard = await dispatch_order(uuid.UUID((await ready_order(client, a["customers"][0], rest))["id"]))
    with monkeypatch.context() as redis_is_reconnecting:

        async def lost(*_: object) -> None: ...

        redis_is_reconnecting.setattr("app.dispatch.engine.publish_rider_event", lost)
        missed = await dispatch_order(uuid.UUID((await ready_order(client, a["customers"][1], rest))["id"]))
    await asyncio.sleep(1.2)  # several quiet moments: each offer is told once
    ((_, seen_at),) = await get_redis().zrange(alive, 0, -1, withscores=True)
    assert seen_at > opened_at + 0.5  # it goes on counting as open for the other processes
    hub.end_all()
    events = events_of((await asyncio.wait_for(feed, timeout=5)).text)
    told = [e for e in events if e["type"] == "offer"]
    assert [e["offer_id"] for e in told] == [str(heard.offer_id), str(missed.offer_id)]
    assert told[0].keys() - {"ts"} <= told[1].keys()  # whichever way it comes, it says the same
    assert all("T" in e["expires_at"] for e in told)


async def test_a_rider_is_told_of_an_offer_once(client):
    """The feed begins with what is open. The message about that same offer may still be on its way."""
    a = await actors(client, riders=1)
    rest, rider = a["restaurants"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    result = await dispatch_order(uuid.UUID((await ready_order(client, a["customers"][0], rest))["id"]))
    feed = asyncio.create_task(client.get(f"/api/riders/{rider['id']}/stream", headers=auth(rider)))
    await until(lambda: hub.connections == 1)
    await asyncio.sleep(0.1)
    for event in (result.offer, {**result.offer, "offer_id": "another"}, {**result.offer, "offer_id": "another"}):
        await publish_rider_event(get_redis(), rider["id"], event)
    await asyncio.sleep(0.2)
    hub.end_all()
    first, *rest_of_them = events_of((await asyncio.wait_for(feed, timeout=5)).text)
    assert [offer["offer_id"] for offer in first["offers"]] == [str(result.offer_id)]
    assert [event["offer_id"] for event in rest_of_them if event["type"] == "offer"] == ["another"]


async def test_a_rider_is_told_whatever_happens_to_their_orders(client):
    """Somebody rides to a restaurant, or thinks about an offer, and it is gone: they have to hear that at once."""
    a = await actors(client, riders=1, capacity=1)
    cust, rest, rider = a["customers"][0], a["restaurants"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    feed = asyncio.create_task(client.get(f"/api/riders/{rider['id']}/stream", headers=auth(rider)))
    await until(lambda: hub.connections == 1)
    await asyncio.sleep(0.1)
    withdrawn, cancelled, ignored = [await ready_order(client, cust, rest) for _ in range(3)]
    await dispatch_order(uuid.UUID(withdrawn["id"]))
    await set_status(client, withdrawn, rest, "CANCELLED")
    await give(client, cancelled, rider)
    await set_status(client, cancelled, rest, "CANCELLED")
    await dispatch_order(uuid.UUID(ignored["id"]))
    await expire_offers("TRUE", "timeout")
    await asyncio.sleep(0.2)
    hub.end_all()
    heard = [(event["type"], event["order_id"]) for event in events_of((await asyncio.wait_for(feed, timeout=5)).text)[1:-1]]
    assert heard == [
        ("offer", withdrawn["id"]), ("offer_withdrawn", withdrawn["id"]),
        ("offer", cancelled["id"]), ("assigned", cancelled["id"]), ("order_cancelled", cancelled["id"]),
        ("offer", ignored["id"]), ("offer_expired", ignored["id"]),
    ]  # fmt: skip


async def test_a_stream_that_ended_is_no_longer_counted(client):
    """In Redis too, where all API processes count together. Otherwise five page loads, and every later one closes another."""
    a = await actors(client, riders=1)
    who, person = a["riders"][0], uuid.UUID(a["riders"][0]["id"])
    feed = asyncio.create_task(client.get(f"/api/riders/{who['id']}/stream", headers=auth(who)))
    await until(lambda: hub.connections == 1)
    counted = [keys.streams(person, keys.rider_channel(person)), keys.streams(person), keys.streams_alive(person)]
    await asyncio.sleep(0.1)
    assert [await get_redis().zcard(key) for key in counted] == [1, 1, 1]
    feed.cancel()
    await asyncio.gather(feed, return_exceptions=True)
    await until(lambda: hub.connections == 0)
    await asyncio.sleep(0.1)
    assert [await get_redis().zcard(key) for key in counted] == [0, 0, 0]


async def test_times_look_the_same_in_every_event(client):
    """The offers that a feed begins with said "2026-12-23 18:02:11+00:00". Safari cannot read that as a date."""
    a = await actors(client, riders=1)
    rest, rider = a["restaurants"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    live = (await dispatch_order(uuid.UUID((await ready_order(client, a["customers"][0], rest))["id"]))).offer
    feed = asyncio.create_task(client.get(f"/api/riders/{rider['id']}/stream", headers=auth(rider)))
    await until(lambda: hub.connections == 1)
    await asyncio.sleep(0.2)
    hub.end_all()
    first = events_of((await asyncio.wait_for(feed, timeout=5)).text)[0]
    assert first["type"] == "connected" and first["offers"][0]["expires_at"] == live["expires_at"]


def test_eta_counts_down_and_has_sensible_stages():
    now = time.time()
    base = {
        "id": "o1", "status": "PICKED_UP", "rider_id": "r1", "prep_minutes": 15,
        "pickup_lat": 12.97, "pickup_lng": 77.59, "dropoff_lat": 12.99, "dropoff_lng": 77.61,
        "accepted_at": now - 600, "picked_up_at": now - 60,
    }
    far = compute_eta(base, {"lat": 12.972, "lng": 77.592, "speed_kmh": 20}, now)
    near = compute_eta(base, {"lat": 12.988, "lng": 77.608, "speed_kmh": 20}, now)
    assert far.stage == near.stage == "on_the_way"
    assert far.seconds > near.seconds > 0
    # ~3 km at 20 km/h with a 1.3 road factor is roughly 12 minutes
    assert 8 <= far.minutes <= 15

    cooking = compute_eta({**base, "status": "ACCEPTED", "rider_id": None, "accepted_at": now - 300}, None, now)
    assert cooking.stage == "preparing" and cooking.seconds > far.seconds
    waiting = compute_eta({**base, "status": "READY", "rider_id": None}, None, now)
    assert waiting.stage == "finding_rider"
    assert compute_eta({**base, "status": "DELIVERED"}, None, now).seconds == 0
    assert compute_eta({**base, "status": "CANCELLED"}, None, now) is None


async def until(condition, seconds: float = 5) -> None:
    deadline = time.time() + seconds
    while not condition():
        assert time.time() < deadline, "did not happen in time"
        await asyncio.sleep(0.02)


async def test_one_person_cannot_pile_up_streams(client):
    """The newest five of one person on one order stay open. The oldest goes, not the newest: a phone that lost its
    network leaves dead streams behind, and the one it opens next has to work."""
    a = await actors(client, riders=1)
    cust, rest, rider = a["customers"][0], a["restaurants"][0], a["riders"][0]
    order = await place(client, cust, rest)

    async def open_seven(path: str, who: dict) -> list[asyncio.Task]:
        before, tasks = hub.connections, []
        for i in range(7):
            tasks.append(asyncio.create_task(client.get(path, headers=auth(who))))
            if i < 5:
                await until(lambda n=before + i + 1: hub.connections == n)
            else:
                await until(tasks[i - 5].done)
        assert [t.done() for t in tasks] == [True, True] + [False] * 5 and hub.connections == before + 5
        last = events_of(tasks[0].result().text)[-1]
        assert last["type"] == "closed" and last["reason"] == "opened_elsewhere"
        return tasks[2:]

    path = f"/api/orders/{order['id']}/track"
    kitchen = asyncio.create_task(client.get(path, headers=auth(rest)))
    await until(lambda: hub.connections == 1)
    mine = await open_seven(path, cust)
    assert not kitchen.done()  # somebody else's stream is not affected
    await set_status(client, order, cust, "CANCELLED")
    for task in (kitchen, *mine):  # the ones that stayed open missed nothing
        assert events_of((await asyncio.wait_for(task, timeout=5)).text)[-1]["status"] == "CANCELLED"
    assert hub.connections == 0

    feeds = await open_seven(f"/api/riders/{rider['id']}/stream", rider)  # never ends by itself
    for task in feeds:
        task.cancel()
    await asyncio.gather(*feeds, return_exceptions=True)
    await until(lambda: hub.connections == 0)


async def test_a_browser_stays_away_from_a_stream_that_is_over(client):
    """EventSource opens a stream again after any end, 3 s later, for ever, and says which event it saw last. Only the answer
    204 stops it. Every page left open on a delivered order kept asking; and of six pages on one order, the one closed to
    make room came straight back and closed the next."""
    a = await actors(client, riders=1, customers=2)
    cust, stranger, rest, rider = *a["customers"], a["restaurants"][0], a["riders"][0]
    order = await place(client, cust, rest)
    track, feed = f"/api/orders/{order['id']}/track", f"/api/riders/{rider['id']}/stream"

    def streams() -> set:
        return {stream for listening in hub._queues.values() for stream in listening}

    async def opened(path: str, who: dict, last_seen: str = "") -> asyncio.Task:
        """Until the stream is open, or was answered at once: on a busy machine that takes longer than any fixed time."""
        before = streams()
        task = asyncio.create_task(client.get(path, headers=auth(who) | ({"Last-Event-ID": last_seen} if last_seen else {})))
        await until(lambda: task.done() or streams() - before)
        return task

    def last_id(body: str) -> str:
        return [line[4:] for line in body.splitlines() if line.startswith("id: ")][-1]

    for path, who in ((track, cust), (feed, rider)):
        pages = [await opened(path, who) for _ in range(6)]
        await until(pages[0].done)
        await asyncio.sleep(0.1)  # and nobody else has to go
        assert [page.done() for page in pages] == [True] + [False] * 5
        back = await opened(path, who, last_id(pages[0].result().text))
        assert back.done() and back.result().status_code == 204 and [page.done() for page in pages] == [True] + [False] * 5
        if path == feed:
            hub.end_all()  # an update of the server: those streams are not over
            texts = [response.text for response in await asyncio.wait_for(asyncio.gather(*pages[1:]), timeout=5)]
            assert all(events_of(text)[-1]["reason"] == "restarting" and "id: end" not in text for text in texts)
            hub._stopping = False
        else:
            await set_status(client, order, cust, "CANCELLED")
            for response in await asyncio.wait_for(asyncio.gather(*pages[1:]), timeout=5):
                again = await opened(path, who, last_id(response.text))
                assert again.done() and again.result().status_code == 204
    missed_the_end = await opened(track, cust, "1766500000000")  # cut off earlier: they do not know yet
    assert events_of((await asyncio.wait_for(missed_the_end, timeout=5)).text)[-1]["status"] == "CANCELLED"
    assert (await opened(track, stranger, "end")).result().status_code == 403


async def test_a_server_that_has_started_hears_every_message(client):
    """If it took requests before it listens, its first customers would look at a still picture until the next check. Having asked
    Redis for the messages is not enough: this failed once in a while until we waited for its yes."""
    redis = get_redis()
    for _ in range(50):
        listener = RealtimeHub()
        stream = listener.subscribe("rt:order:1", "somebody")
        await listener.start(redis)
        try:
            await redis.publish("rt:order:1", "hello")
            assert await asyncio.wait_for(stream.get(), 2) == "hello"
        finally:
            await listener.stop()


async def test_only_the_last_event_of_a_finished_order_says_that_it_was_the_last(client):
    """If any other event did, a browser whose connection broke would stay away while the food is still on its way."""
    a = await actors(client, riders=1)
    cust, rest = a["customers"][0], a["restaurants"][0]
    order = await place(client, cust, rest)
    track = f"/api/orders/{order['id']}/track"
    page = asyncio.create_task(client.get(track, headers=auth(cust)))
    await until(lambda: hub.connections == 1)
    before = time.time() * 1000
    await pay(client, order)
    await set_status(client, order, cust, "CANCELLED")
    body = (await asyncio.wait_for(page, timeout=5)).text
    *others, last = [line[4:] for line in body.splitlines() if line.startswith("id: ")]
    assert last == "end" and len(others) >= 2
    assert all(before - 5000 < int(number) < time.time() * 1000 + 1 for number in others)
    rider = a["riders"][0]
    feed = asyncio.create_task(client.get(f"/api/riders/{rider['id']}/stream", headers=auth(rider)))
    await until(lambda: hub.connections == 1)
    await publish_rider_event(get_redis(), rider["id"], {"type": "assigned", "order_id": order["id"]})
    await asyncio.sleep(0.1)
    hub.end_all()
    ids = [line[4:] for line in (await asyncio.wait_for(feed, timeout=5)).text.splitlines() if line.startswith("id: ")]
    assert ids and all(number.isdigit() for number in ids)


async def test_a_stream_ends_with_the_token_that_opened_it(client, monkeypatch):
    """Otherwise a phone that was logged out hours ago still hears about every offer and every position."""
    monkeypatch.setattr("app.riders.router.ALIVE_EVERY_SECONDS", 0.2)
    monkeypatch.setattr("app.orders.router.HEARTBEAT_SECONDS", 0.2)
    a = await actors(client, riders=1)
    cust, rider = a["customers"][0], a["riders"][0]
    order = await place(client, cust, a["restaurants"][0])
    for path, who in ((f"/api/orders/{order['id']}/track", cust), (f"/api/riders/{rider['id']}/stream", rider)):
        short = {"token": create_token(uuid.UUID(who["id"]), "customer" if who is cust else "rider", ttl_seconds=2)}
        response = await asyncio.wait_for(client.get(path, headers=auth(short)), timeout=5)
        events = events_of(response.text)
        assert response.status_code == 200 and len(events) >= 2
        assert events[-1] == {"type": "closed", "reason": "token_expired"}
        assert (await client.get(path, headers=auth(short))).status_code == 401  # what a browser gets when it comes back


async def test_a_stream_left_while_it_is_being_registered_is_forgotten(client, monkeypatch):
    """The registration waits for Redis. Somebody who left at that very moment once stayed in the books for ever."""
    a = await actors(client, riders=1)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    registering = asyncio.Event()

    async def slow_claim(*_: object) -> None:
        registering.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(hub, "claim", slow_claim)
    for path, who in ((f"/api/orders/{order['id']}/track", a["customers"][0]), (f"/api/riders/{a['riders'][0]['id']}/stream", a["riders"][0])):
        registering.clear()
        leaving = asyncio.create_task(client.get(path, headers=auth(who)))
        await asyncio.wait_for(registering.wait(), 5)
        assert hub.connections == 1
        leaving.cancel()
        await asyncio.gather(leaving, return_exceptions=True)
        await until(lambda: hub.connections == 0)


def test_the_total_number_of_streams_per_person_is_limited_too():
    gateway = RealtimeHub()
    queues = [gateway.subscribe(f"rt:order:{i}", "asha") for i in range(501)]
    other = gateway.subscribe("rt:order:0", "ravi")
    assert gateway.connections == 501  # 500 of hers and one of his
    assert queues[0].get_nowait() is None and queues[1].empty() and other.empty()
    gateway.unsubscribe("rt:order:0", queues[0], "asha")  # already closed: nothing changes
    assert gateway.connections == 501
    for i, queue in enumerate(queues[1:], start=1):
        gateway.unsubscribe(f"rt:order:{i}", queue, "asha")
    gateway.unsubscribe("rt:order:0", other, "ravi")
    assert gateway.connections == 0 and not gateway._queues and not gateway._open  # and nothing is left in memory


@pytest.mark.parametrize("kmh", [18, 25, 35])
async def test_the_eta_does_not_jump_when_a_rider_sets_off(client, monkeypatch, kmh):
    """They wait at the restaurant, then ride 3 km at a steady speed, pinging every 5 s. The ETA once went from 12 to 25
    minutes in that moment, because the waiting counted as very slow riding."""
    clock = [time.time()]
    monkeypatch.setattr(locations, "time", SimpleNamespace(time=lambda: clock[0]))
    rider, km = uuid.uuid4(), 1 / 111.195
    state = {"id": "o1", "status": "PICKED_UP", "rider_id": str(rider), "prep_minutes": 15,
             "pickup_lat": 12.97, "pickup_lng": 77.59, "dropoff_lat": 12.97 + 3 * km, "dropoff_lng": 77.59}  # fmt: skip

    async def eta_after(ridden_km: float) -> int:
        clock[0] += 5
        await locations.record_ping(get_redis(), rider, 12.97 + ridden_km * km, 77.59)
        return compute_eta(state, await get_rider_location(get_redis(), rider), clock[0]).seconds

    waiting = [await eta_after(0) for _ in range(8)][-1]
    shown = [await eta_after(kmh * 5 * i / 3600) for i in range(1, 21)]
    assert max(shown) <= waiting * 1.05, [round(s / 60, 1) for s in shown]
    ridden = kmh * 5 * 20 / 3600
    assert shown[-1] == pytest.approx((3 - ridden) * 1.3 / kmh * 3600, rel=0.1)  # and it has learned their real speed
    at_a_red_light = [await eta_after(ridden) for _ in range(6)]
    assert max(at_a_red_light) - shown[-1] <= 2


async def test_the_eta_keeps_updating_while_nothing_happens(client, monkeypatch):
    """The food is cooking and nobody moves: the customer still sees the time go down."""
    monkeypatch.setattr("app.orders.router.HEARTBEAT_SECONDS", 0.6)
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    order = await place(client, cust, rest)
    await pay(client, order)
    stream = asyncio.create_task(client.get(f"/api/orders/{order['id']}/track", headers=auth(cust)))
    await asyncio.sleep(2.8)
    await set_status(client, order, cust, "CANCELLED")
    events = events_of((await asyncio.wait_for(stream, timeout=5)).text)
    quiet = [e for e in events if e["type"] == "eta"]
    assert len(quiet) >= 3 and all(e["status"] == "ACCEPTED" and e["eta"]["stage"] == "preparing" for e in quiet)
    assert quiet[-1]["eta_seconds"] < events[0]["eta_seconds"]


async def test_the_customer_is_told_when_the_riders_phone_goes_silent(client):
    a = await actors(client, riders=1, customers=2)
    (cust, other), rest, rider = a["customers"], a["restaurants"][0], a["riders"][0]
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    await give(client, order, rider)
    await set_status(client, order, rider, "PICKED_UP")
    done = await ready_order(client, other, rest)  # one they already delivered: nobody is waiting for that any more
    await give(client, done, rider)
    for status in ("PICKED_UP", "DELIVERED"):
        await set_status(client, done, rider, status)
    stream = asyncio.create_task(client.get(f"/api/orders/{order['id']}/track", headers=auth(cust)))
    await until(lambda: hub.connections == 1)
    await asyncio.sleep(0.2)
    await get_redis().zadd("riders:seen", {rider["id"]: time.time() - 61})
    assert await presence_once() == [rider["id"]]
    await ping(client, rider, rest["lat"] + 0.001, rest["lng"])  # and back again
    await set_status(client, order, rider, "DELIVERED")
    events = events_of((await asyncio.wait_for(stream, timeout=5)).text)
    assert [(e["type"], e["rider"] and e["rider"]["online"]) for e in events] == [
        ("snapshot", True), ("rider_offline", False), ("location", True), ("status", None)]  # fmt: skip


async def test_the_customer_sees_which_way_the_rider_is_heading(client):
    a = await actors(client, riders=1)
    cust, rest, rider = a["customers"][0], a["restaurants"][0], a["riders"][0]
    await ping(client, rider, 12.97, 77.59)
    order = await ready_order(client, cust, rest)
    await give(client, order, rider)

    async def heading() -> float | None:
        return (await client.get(f"/api/orders/{order['id']}", headers=auth(cust))).json()["rider"]["heading"]

    assert await heading() is None  # their phone did not say, and we do not guess
    here = {"lat": 12.97, "lng": 77.60, "heading": 90}
    assert (await client.post(f"/api/riders/{rider['id']}/location", json=here, headers=auth(rider))).status_code == 200
    assert await heading() == 90


async def test_the_customer_hears_that_their_payment_has_arrived(client):
    """Also when nothing else happens yet: this kitchen confirms its orders itself, and the first payment is only a part."""
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    await sql("UPDATE restaurants SET auto_accept = false")
    order = await place(client, cust, rest, price=100)
    stream = asyncio.create_task(client.get(f"/api/orders/{order['id']}/track", headers=auth(cust)))
    await until(lambda: hub.connections == 1)
    await asyncio.sleep(0.2)
    for amount in (60, 40):
        await send_webhook(client, webhook_body(order["id"], amount))
    await set_status(client, order, rest, "ACCEPTED")
    await set_status(client, order, rest, "CANCELLED")
    events = events_of((await asyncio.wait_for(stream, timeout=5)).text)
    assert [(event["type"], event["status"], event.get("payment_status")) for event in events] == [
        ("snapshot", "PLACED", None), ("status", "PLACED", "UNDERPAID"), ("status", "PLACED", "PAID"), ("status", "ACCEPTED", None), ("status", "CANCELLED", None),
    ]  # fmt: skip


async def test_nobody_else_is_told_that_a_rider_went_silent(client, monkeypatch):
    """What a rider carries is only cached. If the list says too much, that must not worry other people."""
    a = await actors(client, riders=2, customers=3)
    (silent, other), rest = a["riders"], a["restaurants"][0]
    await ping(client, silent, rest["lat"], rest["lng"])
    mine, over = [await ready_order(client, cust, rest) for cust in a["customers"][:2]]
    for order in (mine, over):
        await give(client, order, silent)
    for status in ("PICKED_UP", "DELIVERED"):
        await set_status(client, over, silent, status)
    await ping(client, silent, rest["lat"] + 0.05, rest["lng"])
    await ping(client, other, rest["lat"], rest["lng"])
    theirs = await ready_order(client, a["customers"][2], rest)
    await give(client, theirs, other)

    told = []

    async def note(_redis, order_id: str, what: str, **_) -> None:
        told.append((order_id, what))

    monkeypatch.setattr(worker, "publish_order_event", note)
    await get_redis().sadd(keys.rider_orders(silent["id"]), over["id"], theirs["id"], str(uuid.uuid4()))
    await get_redis().zadd(keys.RIDERS_SEEN, {silent["id"]: time.time() - 61})
    assert await presence_once() == [silent["id"]] and told == [(mine["id"], "rider_offline")]


# ---------- a rider who rides slowly is riding


async def test_a_rider_riding_slowly_through_town_is_not_standing_still(client, monkeypatch):
    """At 14.4 km/h a ping every 5 s is 20 m on. Measured ping to ping, that stayed under the 30 m that count as moving,
    and for three minutes the delay analysis told customers that their rider had not moved."""
    clock = [time.time() - 600]
    monkeypatch.setattr(locations.time, "time", lambda: clock[0])
    redis, riding, standing = get_redis(), uuid.uuid4(), uuid.uuid4()
    for i in range(37):
        clock[0] += 5
        await locations.record_ping(redis, riding, 12.97 + i * 0.020 / 111.2, 77.59)
        jitter = 0.008 / 111.2 * (1 if i % 2 else -1)  # GPS noise of 8 m around one spot never adds up to moving
        await locations.record_ping(redis, standing, 12.97 + jitter, 77.59 + jitter)
    moved = {rider: float(await redis.hget(keys.rider_location(rider), "moved_at")) for rider in (riding, standing)}
    assert clock[0] - moved[riding] < 10
    assert clock[0] - moved[standing] > 170


async def test_streams_end_by_themselves_when_the_server_is_told_to_stop(client):
    """uvicorn waits for open requests before it stops, so a stream that never ends would hold up every update."""
    a = await actors(client, riders=1)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    paths = ((f"/api/orders/{order['id']}/track", a["customers"][0]), (f"/api/riders/{a['riders'][0]['id']}/stream", a["riders"][0]))
    streams = [asyncio.create_task(client.get(path, headers=auth(who))) for path, who in paths]
    await until(lambda: hub.connections == 2)
    told = []
    before = signal.signal(signal.SIGTERM, lambda *_: told.append("uvicorn"))  # stands in for uvicorn's own handler
    try:
        with streams_end_when_told_to_stop():
            signal.raise_signal(signal.SIGTERM)
            for stream in await asyncio.wait_for(asyncio.gather(*streams), timeout=2):
                last = events_of(stream.text)[-1]
                assert last["type"] == "closed" and last["reason"] == "restarting"
            late = await asyncio.wait_for(client.get(paths[0][0], headers=auth(paths[0][1])), timeout=2)
            assert events_of(late.text)[-1]["reason"] == "restarting"
        assert told == ["uvicorn"] and hub.connections == 0
    finally:
        signal.signal(signal.SIGTERM, before)
