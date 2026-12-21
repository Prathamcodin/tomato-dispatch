"""Live tracking (SSE) and the ETA model."""

import asyncio
import json
import time
import uuid

from app.dispatch.engine import dispatch_order
from app.tracking.eta import compute_eta
from tests.helpers import actors, auth, ping, ready_order, set_status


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
