"""Load simulator: N moving riders, M orders over D seconds, then checks the safety rules.

    python scripts/simulate.py                                  # 100 riders, 200 orders, 120 s
    python scripts/simulate.py --orders 300 --duration 120      # the load scenario in the brief
    python scripts/simulate.py --base-url https://your-app.example.com

Each rider pings its position, polls for offers, accepts most of them (some are ignored on
purpose to exercise the 30-second timeout), and drives the planned stops: collect, deliver.
Every accept is sent several times in parallel to provoke races. A few riders go silent
mid-run to exercise the 60-second offline rule. Movement is time-warped (default 360 km/h, a
ping every second) so deliveries finish inside a short run.

At the end it verifies, from the client side and from the server's own view:
  - no order was accepted by two riders (and every assigned order belongs to its accepter)
  - no rider ever carried more than their capacity
  - no order was left waiting while a rider with a free slot was in range (sampled every second)
  - the run really happened: every order created, paid and made ready, on schedule, with no unexpected error,
    and assigned by the end (--min-assigned, 98%: a few offers may still be open)
Exit code 1 if anything failed, or if it could not be checked. The server's own view needs an admin login
(ADMIN_EMAIL, ADMIN_PASSWORD or the options below); --client-only passes without it.
The report shows the state at the end of --duration apart from the state after the extra time (--drain).
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import random
import statistics
import sys
import time
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime

import httpx

sys.path.insert(0, __file__.rsplit("scripts", 1)[0])
from app.core.geo import haversine_km, move_towards  # noqa: E402
from app.dispatch.route import plan_route  # noqa: E402

# The server's rules, for judging whether an order waited for a good reason.
RADIUS_KM = 8.0
ASK_AGAIN_AFTER_SECONDS = 60


# How a rider may lose an accept: everything else is an error.
EXPECTED_REFUSALS = {"OFFER_ALREADY_ACCEPTED", "OFFER_EXPIRED", "OFFER_NOT_AVAILABLE", "ORDER_NOT_AVAILABLE", "ORDER_ALREADY_ASSIGNED",
                     "RIDER_AT_CAPACITY"}


@dataclass
class Outcome:
    """What a run has to answer for."""

    expected: int
    created: int
    paid: int
    ready: int
    checked: int  # orders read back from the server at the end
    assigned: int
    placing_seconds: float
    duration: float
    min_assigned: float = 0.98
    double: int = 0
    mismatched: int = 0
    over_capacity: int = 0
    errors: dict = field(default_factory=dict)
    crashed: list = field(default_factory=list)
    server_invariants: dict | None = field(default_factory=lambda: {"orders_with_two_accepted_offers": 0, "riders_over_capacity": 0})
    waiting_checks: int = 1  # how often we managed to look for orders that wait for no reason
    needless_waits: int = 0
    client_only: bool = False


def problems(o: Outcome) -> list[str]:
    """Why the run does not count as a success. Empty: it does."""
    found = []
    if o.double or o.mismatched or o.over_capacity:
        found.append(f"SAFETY: {o.double} orders accepted twice, {o.mismatched} assigned to somebody else, {o.over_capacity} riders over capacity")
    if o.server_invariants and any(o.server_invariants.values()):
        found.append(f"SAFETY: the server reports {o.server_invariants}")
    if o.needless_waits:
        found.append(f"{o.needless_waits} orders waited while a free rider was in range")
    for name, count in (("created", o.created), ("paid", o.paid), ("made ready", o.ready), ("read back at the end", o.checked)):
        if count != o.expected:
            found.append(f"only {count} of {o.expected} orders were {name}")
    if o.assigned < o.expected * o.min_assigned:
        found.append(f"only {o.assigned} of {o.expected} orders had a rider by the end")
    if o.placing_seconds > o.duration * 1.05 + 5:
        found.append(f"placing the orders took {o.placing_seconds:.0f} s instead of {o.duration:.0f} s, so the load was lower than asked for")
    if o.errors:
        found.append(f"unexpected errors: {o.errors}")
    if o.crashed:
        found.append(f"{len(o.crashed)} simulator tasks crashed, first: {o.crashed[0]}")
    if not o.client_only and (not o.server_invariants or not o.waiting_checks):
        found.append("the server's own view could not be checked: pass the admin login, or --client-only")
    return found


def _write_json(path: str, data: dict) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)


def sign(secret: str, raw: bytes) -> str:
    t = int(time.time())
    return f"t={t},v1={hmac.new(secret.encode(), f'{t}.'.encode() + raw, hashlib.sha256).hexdigest()}"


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
    let_go: dict = field(default_factory=dict)  # (order, rider) -> when they were asked and did not answer
    waiting_samples: int = 0  # one per waiting order per second
    needless_waits: list = field(default_factory=list)
    waiting_checks: int = 0
    crashed: list = field(default_factory=list)


class Sim:
    def __init__(self, args: argparse.Namespace, client: httpx.AsyncClient) -> None:
        self.a = args
        self.c = client
        self.s = Stats()
        self.stop = asyncio.Event()
        self.rng = random.Random(args.seed)
        self.background: list[asyncio.Task] = []

    async def finish(self, name: str, tasks: list[asyncio.Task]) -> None:
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(result, Exception):
                self.s.crashed.append(f"{name}: {result!r}")

    def progress(self) -> dict:
        s = self.s
        return {"created": s.created, "paid": s.paid, "ready": s.ready, "accepted_by_a_rider": s.accepts_won,
                "ready_without_a_rider": s.ready - s.accepts_won, "picked_up": s.picked, "delivered": s.delivered}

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

    def expect(self, r: httpx.Response | None, what: str, status: int = 200) -> bool:
        """Anything but the expected answer is an error of the run (call() has counted lost connections and 5xx)."""
        if r is not None and r.status_code != status and r.status_code < 500:
            self.s.errors[f"{what}:{r.status_code}"] += 1
        return r is not None and r.status_code == status

    # ---------- riders ----------

    async def rider(self, rider: dict, silent_after: float | None) -> None:
        pos = (rider["lat"], rider["lng"])
        jobs: list[dict] = []  # in the shape the route planner takes
        started = time.time()
        last_ping = time.time() - self.a.ping_interval
        wander = (pos[0] + self.rng.uniform(-0.01, 0.01), pos[1] + self.rng.uniform(-0.01, 0.01))
        while not self.stop.is_set():
            now = time.time()
            if silent_after is not None and now - started > silent_after:
                return  # this rider's phone died: it should go offline after 60 s
            if now - last_ping >= self.a.ping_interval:
                # By the clock, not per ping: a busy laptop must not slow the riders down.
                step = self.a.speed_kmh * min(now - last_ping, 5 * self.a.ping_interval) / 3600
                last_ping = now
                if jobs:
                    stop = plan_route(pos, jobs)[0]
                    lat, lng, arrived = move_towards(pos[0], pos[1], *stop.point, step)
                    pos = (lat, lng)
                    if arrived:
                        await self.arrive(rider, jobs, stop)
                else:
                    lat, lng, arrived = move_towards(pos[0], pos[1], wander[0], wander[1], step / 3)
                    pos = (lat, lng)
                    if arrived:
                        wander = (pos[0] + self.rng.uniform(-0.01, 0.01), pos[1] + self.rng.uniform(-0.01, 0.01))
                r = await self.call("POST", f"/api/riders/{rider['id']}/location", json={"lat": pos[0], "lng": pos[1]}, headers=self.h(rider))
                self.expect(r, "ping")
            await self.poll_offers(rider, jobs)
            await asyncio.sleep(self.a.poll_interval)

    async def poll_offers(self, rider: dict, jobs: list[dict]) -> None:
        r = await self.call("GET", f"/api/riders/{rider['id']}/offers", headers=self.h(rider))
        if not self.expect(r, "offers"):
            return
        for offer in r.json()["offers"]:
            if offer["offer_id"] in rider.setdefault("seen", set()):
                continue
            rider["seen"].add(offer["offer_id"])
            if self.rng.random() > self.a.accept_prob:
                self.s.offers_ignored += 1  # let it time out; the order must move to someone else
                self.s.let_go[offer["order_id"], rider["id"]] = time.time()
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
                    jobs.append({"id": order_id, "status": "READY", "assigned_at": time.time(),
                                 "pickup_lat": offer["pickup"]["lat"], "pickup_lng": offer["pickup"]["lng"],
                                 "dropoff_lat": offer["dropoff"]["lat"], "dropoff_lng": offer["dropoff"]["lng"]})
                else:
                    code = res.json().get("error", {}).get("code", res.status_code)
                    self.s.accepts_lost[code] += 1
                    if code not in EXPECTED_REFUSALS:
                        self.s.errors[f"accept:{code}"] += 1

    async def arrive(self, rider: dict, jobs: list[dict], stop) -> None:
        job = next(j for j in jobs if j["id"] == stop.order_id)
        status = "PICKED_UP" if stop.kind == "pickup" else "DELIVERED"
        r = await self.call("POST", f"/api/orders/{job['id']}/status", json={"status": status}, headers=self.h(rider))
        if r is None:
            return
        if r.status_code == 200 and status == "PICKED_UP":
            job["status"] = "PICKED_UP"
            self.s.picked += 1
            return
        if r.status_code == 200:
            self.s.delivered += 1
        else:
            self.s.errors[f"{status}:{r.status_code}"] += 1
            if r.status_code not in (403, 409):
                return
        jobs.remove(job)
        self.s.load[rider["id"]] -= 1

    # ---------- is anybody waiting for no good reason? ----------

    async def watch_waiting_orders(self) -> None:
        """Every second: which orders are READY with neither a rider nor an offer, and could someone take them?
        One sample can catch an order in the middle of being handed over, so it has to last for three."""
        suspicious: Counter = Counter()
        while not self.stop.is_set():
            await asyncio.sleep(1)
            views = await asyncio.gather(*[self.call("GET", f"/api/ops/{v}", headers=self.admin) for v in ("orders?limit=2000", "riders")])
            if any(v is None or v.status_code != 200 for v in views):
                continue
            self.s.waiting_checks += 1
            orders, riders, now = views[0].json()["orders"], views[1].json()["riders"], time.time()
            free = [r for r in riders if r["active_orders"] + r["open_offers"] < r["capacity"]]
            waiting = {}
            for o in orders:
                if o["status"] == "READY" and not o["rider_id"] and not o["has_open_offer"]:
                    waited = now - datetime.fromisoformat(o["ready_at"]).timestamp()
                    if waited > 2:
                        waiting[o["id"]] = (o, waited)
            self.s.waiting_samples += len(waiting)
            for order_id, (o, waited) in waiting.items():
                here = (o["pickup"]["lat"], o["pickup"]["lng"])
                could = [r for r in free if r["fleet"] in (None, o["fleet"]) and haversine_km(*here, r["lat"], r["lng"]) <= RADIUS_KM
                         and now - self.s.let_go.get((order_id, r["id"]), 0) > ASK_AGAIN_AFTER_SECONDS + 2]
                suspicious[order_id] = suspicious[order_id] + 1 if could else 0
                if suspicious[order_id] == 3:
                    self.s.needless_waits.append({"order_id": order_id, "waited_seconds": round(waited, 1), "free_riders_in_range": len(could)})
            for order_id in set(suspicious) - set(waiting):
                del suspicious[order_id]

    # ---------- orders ----------

    async def order(self, customer: dict, restaurant: dict, watch: bool) -> None:
        body = {
            "restaurant_id": restaurant["id"],
            "items": [{"name": self.rng.choice(["Dosa", "Biryani", "Thali", "Paneer Roll"]), "price": self.rng.choice([90, 150, 220]), "quantity": self.rng.randint(1, 3)}],
            "delivery": {"lat": customer["lat"], "lng": customer["lng"]},
        }
        r = await self.call("POST", "/api/orders", json=body, headers={**self.h(customer), "Idempotency-Key": str(uuid.uuid4())})
        if not self.expect(r, "create", 201):
            return
        order = r.json()
        self.s.created += 1
        self.s.order_ids.append((order["id"], customer))
        if watch:
            self.background.append(asyncio.create_task(self.watch(order["id"], customer)))
        raw = json.dumps({"id": f"evt_{uuid.uuid4().hex}", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": order["total"]}}).encode()
        r = await self.call("POST", "/api/payments/webhook", content=raw, headers={"X-Signature": sign(self.a.secret, raw), "Content-Type": "application/json"})
        if not self.expect(r, "pay"):
            return
        self.s.paid += 1
        r = await self.call("POST", f"/api/orders/{order['id']}/status", json={"status": "ACCEPTED"}, headers=self.h(restaurant))
        self.expect(r, "restaurant accept")
        await asyncio.sleep(self.rng.uniform(*self.a.prep_seconds))
        r = await self.call("POST", f"/api/orders/{order['id']}/status", json={"status": "READY"}, headers=self.h(restaurant))
        if self.expect(r, "ready"):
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
        except httpx.HTTPError as exc:
            if not self.stop.is_set():
                self.s.errors[f"tracking:{type(exc).__name__}"] += 1

    # ---------- run ----------

    async def run(self) -> int:
        a = self.a
        near = {"lat": a.lat, "lng": a.lng}
        r = await self.c.post("/api/eval/actors", json={"riders": a.riders, "restaurants": a.restaurants, "customers": a.customers,
                                                        "near": near, "rider_capacity": a.capacity, "radius_km": a.radius_km})
        r.raise_for_status()
        actors = r.json()
        r = await self.c.post("/api/auth/login", json={"email": a.admin_email, "password": a.admin_password})
        self.admin = {"Authorization": f"Bearer {r.json()['access_token']}"} if r.status_code == 200 else None
        if self.admin:
            self.background.append(asyncio.create_task(self.watch_waiting_orders()))
        else:
            print("no admin login: only the client side can be checked")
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
        self.placing_seconds = time.time() - started
        self.at_the_end_of_duration = self.progress()
        await self.finish("order", orders)
        print(f"{a.orders} orders placed in {self.placing_seconds:.1f} s; draining for up to {a.drain} s ...")

        deadline = time.time() + a.drain
        while time.time() < deadline and self.s.delivered < self.s.ready:  # noqa: ASYNC110 - polling shared counters
            await asyncio.sleep(1)
        self.stop.set()
        await self.finish("rider", riders)
        # A stream only notices the stop with its next event; every other task here ends by itself within a second.
        _, open_streams = await asyncio.wait(self.background, timeout=3) if self.background else ((), ())
        for task in open_streams:
            task.cancel()
        await self.finish("watcher", self.background)
        return await self.verify()

    async def verify(self) -> int:
        s = self.s
        server_assignment = {}
        for order_id, customer in s.order_ids:
            r = await self.call("GET", f"/api/orders/{order_id}", headers=self.h(customer))
            if self.expect(r, "read back"):
                server_assignment[order_id] = r.json()["rider_id"]
        double = [oid for oid, rs in s.winners.items() if len(rs) > 1]
        mismatched = [oid for oid, rs in s.winners.items() if oid in server_assignment and server_assignment[oid] != rs[0]]
        over = {rid: n for rid, n in s.max_load.items() if n > self.a.capacity}
        r = await self.call("GET", "/api/ops/overview", headers=self.admin) if self.admin else None
        overview = r.json() if r is not None and r.status_code == 200 else {}
        server_inv = overview.get("invariants")

        assigned = sum(1 for v in server_assignment.values() if v)
        waits = s.assigned_after
        found = problems(Outcome(
            expected=self.a.orders, created=s.created, paid=s.paid, ready=s.ready, checked=len(server_assignment), assigned=assigned,
            placing_seconds=self.placing_seconds, duration=self.a.duration, min_assigned=self.a.min_assigned,
            double=len(double), mismatched=len(mismatched), over_capacity=len(over), errors=dict(s.errors), crashed=s.crashed,
            server_invariants=server_inv, waiting_checks=s.waiting_checks, needless_waits=len(s.needless_waits),
            client_only=self.a.client_only,
        ))
        report = {
            "passed": not found,
            "problems": found,
            f"after_{self.a.duration:.0f}_seconds": self.at_the_end_of_duration,
            "after_the_extra_time": {"created": s.created, "paid": s.paid, "ready": s.ready, "assigned": assigned, "picked_up": s.picked, "delivered": s.delivered},
            "accepts": {"won": s.accepts_won, "rejected_by_code": dict(s.accepts_lost), "offers_ignored_on_purpose": s.offers_ignored},
            "seconds_ready_to_assigned": {
                "p50": round(statistics.median(waits), 2) if waits else None,
                "p95": round(sorted(waits)[int(len(waits) * 0.95) - 1], 2) if waits else None,
                "max": round(max(waits), 2) if waits else None,
            },
            "placing_seconds": round(self.placing_seconds, 1),
            "safety": {
                "orders_accepted_by_two_riders": len(double),
                "assignment_mismatches": len(mismatched),
                "riders_over_capacity_client_view": len(over),
                "max_load_seen": max(s.max_load.values(), default=0),
                "server_invariants": server_inv,
            },
            "waiting": {
                "order_seconds_without_rider_or_offer": s.waiting_samples if self.admin else None,
                "orders_that_waited_while_a_free_rider_was_in_range": len(s.needless_waits) if self.admin else None,
                "examples": s.needless_waits[:5],
            },
            "live_tracking": {"events_by_type": dict(s.sse_events), "eta_samples": len(s.sse_etas),
                              "eta_range_seconds": [min(s.sse_etas), max(s.sse_etas)] if s.sse_etas else None},
            "errors": dict(s.errors),
            "crashed": s.crashed,
            "server_overview": {k: overview.get(k) for k in ("orders_by_status", "riders_online", "offers_by_outcome", "avg_seconds_ready_to_assigned")},
        }
        print(json.dumps(report, indent=2))
        if self.a.report:
            await asyncio.to_thread(_write_json, self.a.report, report)
        for problem in found:
            print("FAIL:", problem)
        if not found:
            print(f"\nPASS: all {self.a.orders} orders created, paid and ready; zero double assignment; no rider over capacity")
            print("PASS: no order waited while a free rider was in range" if self.admin else "NOT CHECKED: the server's own view")
        return 1 if found else 0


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
    p.add_argument("--min-assigned", type=float, default=0.98, help="share of the orders that must have a rider by the end")
    p.add_argument("--client-only", action="store_true", help="pass without the checks that need an admin login")
    p.add_argument("--report", default="sim-report.json")
    p.add_argument("--admin-email", default=os.environ.get("ADMIN_EMAIL", "admin@tomato.local"))
    p.add_argument("--admin-password", default=os.environ.get("ADMIN_PASSWORD", "admin-password-change-me"))
    args = p.parse_args()
    limits = httpx.Limits(max_connections=400, max_keepalive_connections=200)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=30, limits=limits) as client:
        return await Sim(args, client).run()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
