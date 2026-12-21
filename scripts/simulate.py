"""Load simulator: N moving riders, M orders over D seconds, then checks the safety rules.

    python scripts/simulate.py                                  # 100 riders, 200 orders, 120 s
    python scripts/simulate.py --orders 300 --duration 120      # the load scenario in the brief
    python scripts/simulate.py --base-url https://your-app.example.com

Each rider pings its position, polls for offers, accepts most of them (some are ignored on
purpose to exercise the 30-second timeout), rides to the restaurant, picks up, rides to the
customer and delivers. Every accept is sent several times in parallel to provoke races.
A few riders go silent mid-run to exercise the 60-second offline rule. Movement is
time-warped (default 360 km/h, a ping every second) so deliveries finish inside a short run.

At the end it verifies, from the client side and from the server's own view:
  - no order was accepted by two riders (and every assigned order belongs to its accepter)
  - no rider ever carried more than their capacity
Exit code 1 if either rule was broken.
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import random
import statistics
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field

import httpx

sys.path.insert(0, __file__.rsplit("scripts", 1)[0])
from app.core.geo import haversine_km, move_towards  # noqa: E402


def _write_json(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)


def sign(secret: str, raw: bytes) -> str:
    t = int(time.time())
    return f"t={t},v1={hmac.new(secret.encode(), f'{t}.'.encode() + raw, hashlib.sha256).hexdigest()}"


@dataclass
class Job:
    order_id: str
    pickup: tuple[float, float]
    dropoff: tuple[float, float]
    picked: bool = False


@dataclass
class Stats:
    created: int = 0
    paid: int = 0
    ready: int = 0
    accepts_won: int = 0
    accepts_lost: Counter = field(default_factory=Counter)
    offers_ignored: int = 0
    picked: int = 0
    delivered: int = 0
    errors: Counter = field(default_factory=Counter)
    ready_at: dict = field(default_factory=dict)
    assigned_after: list = field(default_factory=list)
    winners: dict = field(default_factory=lambda: defaultdict(list))
    load: Counter = field(default_factory=Counter)
    max_load: Counter = field(default_factory=Counter)
    sse_events: Counter = field(default_factory=Counter)
    sse_etas: list = field(default_factory=list)
    order_ids: list = field(default_factory=list)


class Sim:
    def __init__(self, args: argparse.Namespace, client: httpx.AsyncClient) -> None:
        self.a = args
        self.c = client
        self.s = Stats()
        self.stop = asyncio.Event()
        self.rng = random.Random(args.seed)

    @staticmethod
    def h(actor: dict) -> dict:
        return {"Authorization": f"Bearer {actor['token']}"}

    async def call(self, method: str, url: str, **kw) -> httpx.Response | None:
        try:
            r = await self.c.request(method, url, **kw)
        except httpx.HTTPError as exc:
            self.s.errors[f"network:{type(exc).__name__}"] += 1
            return None
        if r.status_code >= 500:
            self.s.errors[f"{r.status_code}:{url.split('/')[2]}"] += 1
        return r

    # ---------- riders ----------

    async def rider(self, rider: dict, silent_after: float | None) -> None:
        pos = (rider["lat"], rider["lng"])
        jobs: list[Job] = []
        step = self.a.speed_kmh * self.a.ping_interval / 3600
        started = time.time()
        last_ping = 0.0
        wander = (pos[0] + self.rng.uniform(-0.01, 0.01), pos[1] + self.rng.uniform(-0.01, 0.01))
        while not self.stop.is_set():
            now = time.time()
            if silent_after is not None and now - started > silent_after:
                return  # this rider's phone died: it should go offline after 60 s
            if now - last_ping >= self.a.ping_interval:
                last_ping = now
                if jobs:
                    job = jobs[0]
                    target = job.dropoff if job.picked else job.pickup
                    lat, lng, arrived = move_towards(pos[0], pos[1], target[0], target[1], step)
                    pos = (lat, lng)
                    if arrived:
                        await self.arrive(rider, jobs)
                else:
                    lat, lng, arrived = move_towards(pos[0], pos[1], wander[0], wander[1], step / 3)
                    pos = (lat, lng)
                    if arrived:
                        wander = (pos[0] + self.rng.uniform(-0.01, 0.01), pos[1] + self.rng.uniform(-0.01, 0.01))
                await self.call("POST", f"/api/riders/{rider['id']}/location", json={"lat": pos[0], "lng": pos[1]}, headers=self.h(rider))
            await self.poll_offers(rider, jobs)
            await asyncio.sleep(self.a.poll_interval)

    async def poll_offers(self, rider: dict, jobs: list[Job]) -> None:
        r = await self.call("GET", f"/api/riders/{rider['id']}/offers", headers=self.h(rider))
        if r is None or r.status_code != 200:
            return
        for offer in r.json()["offers"]:
            if offer["offer_id"] in rider.setdefault("seen", set()):
                continue
            rider["seen"].add(offer["offer_id"])
            if self.rng.random() > self.a.accept_prob:
                self.s.offers_ignored += 1  # let it time out; the order must move to someone else
                continue
            url = f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept"
            results = await asyncio.gather(*[self.call("POST", url, headers=self.h(rider)) for _ in range(self.a.race_accepts)])
            for res in results:
                if res is None:
                    continue
                if res.status_code == 200:
                    order_id = offer["order_id"]
                    self.s.accepts_won += 1
                    self.s.winners[order_id].append(rider["id"])
                    self.s.load[rider["id"]] += 1
                    self.s.max_load[rider["id"]] = max(self.s.max_load[rider["id"]], self.s.load[rider["id"]])
                    if order_id in self.s.ready_at:
                        self.s.assigned_after.append(time.time() - self.s.ready_at[order_id])
                    jobs.append(Job(order_id, (offer["pickup"]["lat"], offer["pickup"]["lng"]), (offer["dropoff"]["lat"], offer["dropoff"]["lng"])))
                else:
                    self.s.accepts_lost[res.json().get("error", {}).get("code", res.status_code)] += 1

    async def arrive(self, rider: dict, jobs: list[Job]) -> None:
        job = jobs[0]
        status = "DELIVERED" if job.picked else "PICKED_UP"
        r = await self.call("POST", f"/api/orders/{job.order_id}/status", json={"status": status}, headers=self.h(rider))
        if r is not None and r.status_code == 200:
            if job.picked:
                jobs.pop(0)
                self.s.delivered += 1
                self.s.load[rider["id"]] -= 1
            else:
                job.picked = True
                self.s.picked += 1
                # carrying several: deliver the nearest drop first
                jobs.sort(key=lambda j: (not j.picked, haversine_km(*j.dropoff, *job.pickup)))
        elif r is not None:
            self.s.errors[f"{status}:{r.status_code}"] += 1
            if r.status_code in (403, 409):
                jobs.pop(0)
                self.s.load[rider["id"]] -= 1

    # ---------- orders ----------

    async def order(self, customer: dict, restaurant: dict, watch: bool) -> None:
        body = {
            "restaurant_id": restaurant["id"],
            "items": [{"name": self.rng.choice(["Dosa", "Biryani", "Thali", "Paneer Roll"]), "price": self.rng.choice([90, 150, 220]), "quantity": self.rng.randint(1, 3)}],
            "delivery": {"lat": customer["lat"], "lng": customer["lng"]},
        }
        r = await self.call("POST", "/api/orders", json=body, headers={**self.h(customer), "Idempotency-Key": str(uuid.uuid4())})
        if r is None or r.status_code != 201:
            self.s.errors[f"create:{r.status_code if r else 'x'}"] += 1
            return
        order = r.json()
        self.s.created += 1
        self.s.order_ids.append((order["id"], customer))
        if watch:
            asyncio.create_task(self.watch(order["id"], customer))
        raw = json.dumps({"id": f"evt_{uuid.uuid4().hex}", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": order["total"]}}).encode()
        r = await self.call("POST", "/api/payments/webhook", content=raw, headers={"X-Signature": sign(self.a.secret, raw), "Content-Type": "application/json"})
        if r is None or r.status_code != 200:
            self.s.errors[f"pay:{r.status_code if r else 'x'}"] += 1
            return
        self.s.paid += 1
        await self.call("POST", f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers=self.h(restaurant))
        await asyncio.sleep(self.rng.uniform(*self.a.prep_seconds))
        r = await self.call("POST", f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers=self.h(restaurant))
        if r is not None and r.status_code == 200:
            self.s.ready += 1
            self.s.ready_at[order["id"]] = time.time()

    async def watch(self, order_id: str, customer: dict) -> None:
        try:
            async with self.c.stream("GET", f"/api/orders/{order_id}/track", headers=self.h(customer), timeout=None) as r:
                async for line in r.aiter_lines():
                    if self.stop.is_set():
                        return
                    if line.startswith("data: "):
                        event = json.loads(line[6:])
                        self.s.sse_events[event["type"]] += 1
                        if event["type"] == "location" and event.get("eta_seconds") is not None:
                            self.s.sse_etas.append(event["eta_seconds"])
                        if event.get("status") in ("DELIVERED", "CANCELLED"):
                            return
        except (httpx.HTTPError, asyncio.CancelledError):
            return

    # ---------- run ----------

    async def run(self) -> int:
        a = self.a
        near = {"lat": a.lat, "lng": a.lng}
        r = await self.c.post("/api/eval/actors", json={"riders": a.riders, "restaurants": a.restaurants, "customers": a.customers,
                                                        "admins": 1, "near": near, "rider_capacity": a.capacity, "radius_km": a.radius_km})
        r.raise_for_status()
        actors = r.json()
        print(f"created {a.riders} riders, {a.restaurants} restaurants, {a.customers} customers near {a.lat},{a.lng}")

        dropouts = set(self.rng.sample(range(a.riders), min(a.dropouts, a.riders)))
        riders = [asyncio.create_task(self.rider(rd, self.rng.uniform(20, 40) if i in dropouts else None))
                  for i, rd in enumerate(actors["riders"])]
        await asyncio.sleep(a.ping_interval + 0.5)

        started = time.time()
        gap = a.duration / max(a.orders, 1)
        orders = []
        for i in range(a.orders):
            orders.append(asyncio.create_task(self.order(self.rng.choice(actors["customers"]), self.rng.choice(actors["restaurants"]), i % max(1, a.orders // a.watch) == 0)))
            await asyncio.sleep(max(0.0, started + (i + 1) * gap - time.time()))
        await asyncio.gather(*orders)
        print(f"{a.orders} orders placed in {time.time() - started:.1f} s; draining for up to {a.drain} s ...")

        deadline = time.time() + a.drain
        while time.time() < deadline and self.s.delivered < self.s.ready:  # noqa: ASYNC110 - polling shared counters
            await asyncio.sleep(1)
        self.stop.set()
        await asyncio.gather(*riders, return_exceptions=True)
        return await self.verify(actors)

    async def verify(self, actors: dict) -> int:
        s = self.s
        server_assignment = {}
        for order_id, customer in s.order_ids:
            r = await self.call("GET", f"/api/orders/{order_id}", headers=self.h(customer))
            if r is not None and r.status_code == 200:
                server_assignment[order_id] = r.json()["rider_id"]
        double = [oid for oid, rs in s.winners.items() if len(rs) > 1]
        mismatched = [oid for oid, rs in s.winners.items() if server_assignment.get(oid) not in (None, rs[0])]
        over = {rid: n for rid, n in s.max_load.items() if n > self.a.capacity}
        overview = (await self.c.get("/api/ops/overview", headers=self.h(actors["admins"][0]))).json()
        server_inv = overview.get("invariants", {})

        assigned = sum(1 for v in server_assignment.values() if v)
        waits = s.assigned_after
        report = {
            "orders": {"created": s.created, "paid": s.paid, "ready": s.ready, "assigned": assigned, "picked_up": s.picked, "delivered": s.delivered},
            "accepts": {"won": s.accepts_won, "rejected_by_code": dict(s.accepts_lost), "offers_ignored_on_purpose": s.offers_ignored},
            "seconds_ready_to_assigned": {
                "p50": round(statistics.median(waits), 2) if waits else None,
                "p95": round(sorted(waits)[int(len(waits) * 0.95) - 1], 2) if waits else None,
                "max": round(max(waits), 2) if waits else None,
            },
            "safety": {
                "orders_accepted_by_two_riders": len(double),
                "assignment_mismatches": len(mismatched),
                "riders_over_capacity_client_view": len(over),
                "max_load_seen": max(s.max_load.values(), default=0),
                "server_invariants": server_inv,
            },
            "live_tracking": {"events_by_type": dict(s.sse_events), "eta_samples": len(s.sse_etas),
                              "eta_range_seconds": [min(s.sse_etas), max(s.sse_etas)] if s.sse_etas else None},
            "server_errors": dict(s.errors),
            "server_overview": {k: overview.get(k) for k in ("orders_by_status", "riders_online", "offers_by_outcome", "avg_seconds_ready_to_assigned")},
        }
        print(json.dumps(report, indent=2))
        if self.a.report:
            await asyncio.to_thread(_write_json, self.a.report, report)
        ok = not double and not mismatched and not over and not any(server_inv.values())
        print("\nRESULT:", "PASS - zero double assignment, no rider over capacity" if ok else "FAIL")
        return 0 if ok else 1


async def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base-url", default="http://localhost:8000")
    p.add_argument("--secret", default="whsec_aiopen_r2_test")
    p.add_argument("--riders", type=int, default=100)
    p.add_argument("--restaurants", type=int, default=25)
    p.add_argument("--customers", type=int, default=80)
    p.add_argument("--orders", type=int, default=200)
    p.add_argument("--duration", type=float, default=120, help="seconds over which orders are placed")
    p.add_argument("--drain", type=float, default=90, help="seconds to wait for deliveries afterwards")
    p.add_argument("--capacity", type=int, default=2)
    p.add_argument("--accept-prob", type=float, default=0.85)
    p.add_argument("--race-accepts", type=int, default=2, help="parallel copies of every accept")
    p.add_argument("--dropouts", type=int, default=3, help="riders that go silent mid-run")
    p.add_argument("--speed-kmh", type=float, default=360, help="time-warped rider speed")
    p.add_argument("--ping-interval", type=float, default=1.0)
    p.add_argument("--poll-interval", type=float, default=0.75)
    p.add_argument("--prep-seconds", type=float, nargs=2, default=(1.0, 4.0))
    p.add_argument("--watch", type=int, default=20, help="orders to follow over SSE")
    p.add_argument("--lat", type=float, default=12.9716)
    p.add_argument("--lng", type=float, default=77.5946)
    p.add_argument("--radius-km", type=float, default=3.0)
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--report", default="sim-report.json")
    args = p.parse_args()
    limits = httpx.Limits(max_connections=400, max_keepalive_connections=200)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=30, limits=limits) as client:
        return await Sim(args, client).run()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
