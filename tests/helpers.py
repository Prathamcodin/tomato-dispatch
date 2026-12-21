import json
import time
import uuid

import httpx

from app.core.config import settings
from app.payments.signature import signature_header

NEAR = {"lat": 12.9716, "lng": 77.5946}


def auth(actor: dict) -> dict:
    return {"Authorization": f"Bearer {actor['token']}"}


async def actors(
    c: httpx.AsyncClient, riders: int = 0, restaurants: int = 1, customers: int = 1, capacity: int = 2, admins: int = 0
) -> dict:
    r = await c.post(
        "/api/eval/actors",
        json={"riders": riders, "restaurants": restaurants, "customers": customers, "admins": admins, "near": NEAR,
              "rider_capacity": capacity},
    )
    assert r.status_code == 200, r.text
    return r.json()


async def ping(c: httpx.AsyncClient, rider: dict, lat: float, lng: float) -> None:
    r = await c.post(f"/api/riders/{rider['id']}/location", json={"lat": lat, "lng": lng}, headers=auth(rider))
    assert r.status_code == 200, r.text


async def place(c: httpx.AsyncClient, customer: dict, restaurant: dict, key: str | None = None, price: float = 100) -> dict:
    headers = {**auth(customer), "Idempotency-Key": key or str(uuid.uuid4())}
    r = await c.post(
        "/api/orders",
        json={"restaurant_id": restaurant["id"], "items": [{"name": "Thali", "price": price, "quantity": 1}],
              "delivery": {"lat": customer["lat"], "lng": customer["lng"]}},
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


async def ready_order(c: httpx.AsyncClient, customer: dict, restaurant: dict) -> dict:
    order = await place(c, customer, restaurant)
    await pay(c, order)  # eval restaurants auto-accept paid orders
    r = await set_status(c, order, restaurant, "READY")
    assert r.status_code == 200, r.text
    return r.json()


def stale_header(raw: bytes, age_seconds: int) -> str:
    return signature_header(settings.webhook_secret, raw, int(time.time()) - age_seconds)
