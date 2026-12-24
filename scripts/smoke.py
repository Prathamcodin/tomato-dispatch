"""End-to-end happy path against a running server, with checks at every step.

    python scripts/smoke.py --base-url http://localhost:8000
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import sys
import time
import uuid

import httpx

SECRET = "whsec_aiopen_r2_test"


def sign(raw: bytes, secret: str, t: int | None = None) -> str:
    t = int(time.time()) if t is None else t
    return f"t={t},v1={hmac.new(secret.encode(), f'{t}.'.encode() + raw, hashlib.sha256).hexdigest()}"


def check(cond: bool, label: str, extra: object = "") -> None:
    print(("PASS " if cond else "FAIL ") + label + (f"  {extra}" if extra != "" else ""))
    if not cond:
        sys.exit(1)


async def main(base: str, secret: str) -> None:
    async with httpx.AsyncClient(base_url=base, timeout=30) as c:
        near = {"lat": 12.9716, "lng": 77.5946}
        r = await c.get("/health")
        check(r.status_code == 200, "the server is there", r.text[:200])
        r = await c.post("/api/eval/actors", json={"riders": 3, "restaurants": 1, "customers": 1, "near": near, "rider_capacity": 2})
        check(r.status_code == 200, "eval actors", r.status_code)
        actors = r.json()
        riders, rest, cust = actors["riders"], actors["restaurants"][0], actors["customers"][0]
        H = lambda tok: {"Authorization": f"Bearer {tok}"}  # noqa: E731

        # Riders come online; rider 0 sits right at the restaurant (which is at `near`), the others further away.
        spots = [(near["lat"], near["lng"]), (near["lat"] + 0.02, near["lng"]), (near["lat"] + 0.04, near["lng"])]
        for rider, (lat, lng) in zip(riders, spots, strict=True):
            r = await c.post(f"/api/riders/{rider['id']}/location", json={"lat": lat, "lng": lng}, headers=H(rider["token"]))
            check(r.status_code == 200, "rider ping", r.json().get("status"))

        key = str(uuid.uuid4())
        body = {"restaurant_id": rest["id"], "items": [{"name": "Dosa", "price": 120, "quantity": 2}], "delivery": {"lat": near["lat"] + 0.02, "lng": near["lng"] + 0.02}}
        r1 = await c.post("/api/orders", json=body, headers={**H(cust["token"]), "Idempotency-Key": key})
        r2 = await c.post("/api/orders", json=body, headers={**H(cust["token"]), "Idempotency-Key": key})
        check(r1.status_code == 201, "order created", r1.text[:200])
        order = r1.json()
        check(r2.json()["id"] == order["id"] and r2.headers.get("Idempotent-Replayed") == "true", "same key returns same order")
        check(order["status"] == "PLACED" and order["total"] == 240.0, "status PLACED, total 240", order["total"])

        r = await c.post(f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers=H(rest["token"]))
        check(r.status_code == 409 and r.json()["error"]["code"] == "INVALID_TRANSITION", "PLACED -> READY rejected")

        event = json.dumps({"id": f"evt_{uuid.uuid4().hex}", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": order["total"]}}).encode()
        bad = await c.post("/api/payments/webhook", content=event, headers={"X-Signature": sign(event, "wrong-secret"), "Content-Type": "application/json"})
        check(bad.status_code == 401 and bad.json()["error"]["code"] == "INVALID_SIGNATURE", "forged webhook rejected")
        old = await c.post("/api/payments/webhook", content=event, headers={"X-Signature": sign(event, secret, int(time.time()) - 3600), "Content-Type": "application/json"})
        check(old.status_code == 401 and old.json()["error"]["code"] == "STALE_WEBHOOK", "old (replayed) webhook rejected")
        header = sign(event, secret)
        ok = await c.post("/api/payments/webhook", content=event, headers={"X-Signature": header, "Content-Type": "application/json"})
        check(ok.status_code == 200 and ok.json()["payment_status"] == "PAID", "valid webhook accepted", ok.json().get("outcome"))
        again = await c.post("/api/payments/webhook", content=event, headers={"X-Signature": header, "Content-Type": "application/json"})
        check(again.status_code == 409 and again.json()["error"]["code"] == "WEBHOOK_REPLAYED", "an exact copy of it is refused")
        retry = await c.post("/api/payments/webhook", content=event, headers={"X-Signature": sign(event, secret, int(time.time()) + 1), "Content-Type": "application/json"})
        check(retry.status_code == 200 and retry.json()["duplicate"] is True, "the provider's own retry, signed again, changes nothing")
        empty = await c.post("/api/orders", json={"restaurant_id": rest["id"], "items": []}, headers={**H(cust["token"]), "Idempotency-Key": str(uuid.uuid4())})
        check(empty.status_code == 422, "an empty order is refused")
        keyless = await c.post("/api/orders", json=body, headers=H(cust["token"]))
        check(keyless.status_code == 400, "an order without an Idempotency-Key is refused")

        r = await c.post(f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers=H(rest["token"]))
        check(r.status_code == 200 and r.json()["status"] == "ACCEPTED", "restaurant accept", r.json().get("status"))
        r = await c.post(f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers=H(rest["token"]))
        check(r.status_code == 200 and r.json()["status"] == "READY", "marked READY")

        offer = None
        for _ in range(40):
            r = await c.get(f"/api/riders/{riders[0]['id']}/offers", headers=H(riders[0]["token"]))
            offers = r.json()["offers"]
            if offers:
                offer = offers[0]
                break
            await asyncio.sleep(0.25)
        check(offer is not None and offer["order_id"] == order["id"], "nearest rider got the offer")

        # Open the live tracking stream before the rider accepts.
        events: list[dict] = []

        async def listen() -> None:
            async with c.stream("GET", f"/api/orders/{order['id']}/track", headers=H(cust["token"])) as resp:
                async for line in resp.aiter_lines():
                    if line.startswith("data: "):
                        events.append(json.loads(line[6:]))
                        if events[-1].get("status") == "DELIVERED":
                            return

        listener = asyncio.create_task(listen())
        await asyncio.sleep(0.5)

        others = await asyncio.gather(*[
            c.post(f"/api/riders/{riders[0]['id']}/offers/{offer['offer_id']}/accept", headers=H(riders[0]["token"])) for _ in range(5)
        ])
        codes = sorted(x.status_code for x in others)
        check(codes.count(200) == 1, "5 parallel accepts -> exactly one wins", codes)

        lat, lng = near["lat"], near["lng"]
        for step in range(3):
            lat, lng = lat + 0.02 / 4, lng + 0.02 / 4
            if step == 0:
                r = await c.post(f"/api/orders/{order['id']}/status", json={"status": "PICKED_UP"}, headers=H(riders[0]["token"]))
                check(r.status_code == 200, "picked up")
            await c.post(f"/api/riders/{riders[0]['id']}/location", json={"lat": lat, "lng": lng}, headers=H(riders[0]["token"]))
            await asyncio.sleep(1.1)

        r = await c.post("/api/support/ask", json={"order_id": order["id"], "question": "Where is my order?"}, headers=H(cust["token"]))
        check(r.status_code == 200 and r.json()["status"] == "PICKED_UP", "support answer grounded in real status", r.json().get("source"))
        print("      answer:", r.json()["answer"])

        r = await c.post(f"/api/orders/{order['id']}/status", json={"status": "DELIVERED"}, headers=H(riders[0]["token"]))
        check(r.status_code == 200 and r.json()["status"] == "DELIVERED", "delivered")
        await asyncio.wait_for(listener, timeout=10)
        kinds = [e["type"] for e in events]
        etas = [e["eta_seconds"] for e in events if e["type"] == "location"]
        check(kinds[0] == "snapshot" and "location" in kinds and "assigned" in kinds, "SSE events arrived", kinds)
        check(len(etas) >= 2 and etas[-1] < etas[0], "ETA goes down as the rider approaches", etas)
        r = await c.get(f"/api/riders/{riders[0]['id']}", headers=H(riders[0]["token"]))
        check(r.json()["active_orders"] == 0, "rider freed after delivery")
        await c.post(f"/api/riders/{riders[0]['id']}/location", json={"lat": lat + 0.01, "lng": lng}, headers=H(riders[0]["token"]))
        r = await c.get(f"/api/orders/{order['id']}", headers=H(cust["token"]))
        check(r.json()["rider"]["lat"] is None, "the rider can no longer be followed after delivery")
        print("\nALL SMOKE CHECKS PASSED")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--secret", default=SECRET)
    args = parser.parse_args()
    asyncio.run(main(args.base_url, args.secret))
