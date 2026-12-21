"""Live tracking (SSE) and the ETA model."""

import asyncio
import json
import time
import uuid
from types import SimpleNamespace

from app.core.db import session_factory
from app.core.security import decode_token
from app.dispatch.engine import dispatch_order
from app.orders import service
from app.tracking.eta import compute_eta
from app.tracking.hub import RealtimeHub, hub
from tests.helpers import actors, auth, give, ping, place, put_restaurant_at, ready_order, set_status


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
