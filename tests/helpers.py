import json
import time
import uuid
from collections.abc import Callable

import httpx
from sqlalchemy import text, update

from app.core import keys
from app.core.config import settings
from app.core.db import session_factory
from app.core.redis import get_redis
from app.core.security import create_token
from app.dispatch.engine import dispatch_order
from app.models import Restaurant
from app.payments.signature import signature_header
from app.support import providers

NEAR = {"lat": 12.9716, "lng": 77.5946}


def auth(actor: dict) -> dict:
    return {"Authorization": f"Bearer {actor['token']}"}


async def sql(statement: str, **params: object) -> None:
    """Change the database directly, usually to make time pass."""
    async with session_factory()() as s, s.begin():
        await s.execute(text(statement), params)


def with_ai_keys(monkeypatch, answer: Callable[[httpx.Request], httpx.Response], *names: str) -> None:
    """As on a server that has keys for these providers (or both). Nothing is ever sent: `answer` stands in for the network."""
    monkeypatch.setattr(settings, "support_enabled", True)
    for name in names or ("gemini", "groq"):
        monkeypatch.setattr(settings, f"{name}_api_key", f"test-only-{name}")
    monkeypatch.setattr(providers, "_paused_until", {})
    monkeypatch.setattr(providers, "_client", httpx.AsyncClient(transport=httpx.MockTransport(answer)))


def keyed(actor: dict) -> dict:
    """Headers for placing one new order."""
    return {**auth(actor), "Idempotency-Key": str(uuid.uuid4())}


def an_admin() -> dict:
    return {"token": create_token(uuid.uuid4(), "admin")}


async def actors(
    c: httpx.AsyncClient, riders: int = 0, restaurants: int = 1, customers: int = 1, capacity: int = 2, online: bool = False
) -> dict:
    """Unlike the hook by itself, riders are offline until the test pings for them: each test says who is around."""
    body = {"riders": riders, "restaurants": restaurants, "customers": customers, "near": NEAR, "rider_capacity": capacity, "online": online, "details": True}
    r = await c.post("/api/eval/actors", json=body)
    assert r.status_code == 200, r.text
    return r.json()


async def ping(c: httpx.AsyncClient, rider: dict, lat: float, lng: float) -> None:
    r = await c.post(f"/api/riders/{rider['id']}/location", json={"lat": lat, "lng": lng}, headers=auth(rider))
    assert r.status_code == 200, r.text


async def put_restaurant_at(restaurant: dict, lat: float, lng: float) -> None:
    """The test hook scatters restaurants at random; tests about distances need them in a known place."""
    restaurant.update(lat=lat, lng=lng)
    async with session_factory()() as s, s.begin():
        await s.execute(update(Restaurant).where(Restaurant.id == uuid.UUID(restaurant["id"])).values(lat=lat, lng=lng))


async def place(
    c: httpx.AsyncClient, customer: dict, restaurant: dict, key: str | None = None, price: float = 100, drop: tuple | None = None
) -> dict:
    headers = {**auth(customer), "Idempotency-Key": key or str(uuid.uuid4())}
    lat, lng = drop or (customer["lat"], customer["lng"])
    r = await c.post(
        "/api/orders",
        json={"restaurant_id": restaurant["id"], "items": [{"name": "Thali", "price": price, "quantity": 1}],
              "delivery": {"lat": lat, "lng": lng}},
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return r.json()


def webhook_body(order_id: str, amount: float, event_id: str | None = None, kind: str = "payment.succeeded") -> bytes:
    return json.dumps({"id": event_id or f"evt_{uuid.uuid4().hex}", "type": kind, "data": {"order_id": order_id, "amount": amount}}).encode()


async def send_webhook(c: httpx.AsyncClient, raw: bytes, header: str | None = None) -> httpx.Response:
    header = header if header is not None else signature_header(settings.webhook_secret, raw)
    return await c.post("/api/payments/webhook", content=raw, headers={"X-Signature": header, "Content-Type": "application/json"})


async def pay(c: httpx.AsyncClient, order: dict) -> httpx.Response:
    r = await send_webhook(c, webhook_body(order["id"], order["total"]))
    assert r.status_code == 200, r.text
    return r


async def set_status(c: httpx.AsyncClient, order: dict, actor: dict, status: str) -> httpx.Response:
    return await c.post(f"/api/orders/{order['id']}/status", json={"status": status}, headers=auth(actor))


async def ready_order(c: httpx.AsyncClient, customer: dict, restaurant: dict, drop: tuple | None = None) -> dict:
    order = await place(c, customer, restaurant, drop=drop)
    await pay(c, order)  # eval restaurants auto-accept paid orders
    r = await set_status(c, order, restaurant, "READY")
    assert r.status_code == 200, r.text
    return r.json()


async def open_offers(c: httpx.AsyncClient, rider: dict) -> list[dict]:
    return (await c.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider))).json()["offers"]


async def accept(c: httpx.AsyncClient, rider: dict, offer_id: object) -> httpx.Response:
    return await c.post(f"/api/riders/{rider['id']}/offers/{offer_id}/accept", headers=auth(rider))


async def give(c: httpx.AsyncClient, order: dict, rider: dict) -> None:
    """Dispatch the order and have this rider accept it."""
    result = await dispatch_order(uuid.UUID(order["id"]))
    assert str(result.rider_id) == rider["id"], f"went to {result.rider_id} ({result.outcome}), not to the expected rider"
    assert (await accept(c, rider, result.offer_id)).status_code == 200


async def clear_queue() -> None:
    """As if a worker had taken every job."""
    await get_redis().delete(keys.DISPATCH_STREAM, keys.DISPATCH_QUEUED)


def stale_header(raw: bytes, age_seconds: int) -> str:
    return signature_header(settings.webhook_secret, raw, int(time.time()) - age_seconds)
