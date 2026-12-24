"""Load simulator: N moving riders, M orders over D seconds, then checks the safety rules.

    python scripts/simulate.py                                  # 100 riders, 200 orders, 120 s
    python scripts/simulate.py --orders 300 --duration 120      # the load scenario in the brief
    python scripts/simulate.py --orders 300 --duration 120 --strict    # no tolerances at all, see below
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
  - every customer who was followed live knows at the end how their order really stands. A stream that breaks off, or closes
    without a word, is opened again like a browser does it, and has to be back within twenty seconds
Exit code 1 if anything failed, or if it could not be checked. The server's own view needs an admin login
(ADMIN_EMAIL, ADMIN_PASSWORD or the options below); --client-only passes without it.
The report shows the state at the end of --duration apart from the state after the extra time (--drain).

--strict forgives nothing. On top of all that:
  - every order was created and paid before the time was up
  - every order without a rider at the end has a reason: somebody is deciding about it, or nobody in reach is free
  - first offers come within half a second (95 of 100), or at least within a second (99 of 100), by the server's own clock:
    counting the orders that found a free rider at once, and also counting all of them
  - every live stream opened and none broke off, and every customer who was followed saw the rider move and the ETA change

--expect-interruptions is for runs in which a server is killed on purpose. Streams may break off then, and have to come back.
And nobody knows whether a request that died with the server was done, so it is sent again, as an app does it: everything in
this API can be sent twice, and the checks above show whether anything happened twice.
--listen makes the riders follow their live feed instead of asking for offers again and again.
"""

import argparse
import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import random
import sys
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime

import httpx

sys.path.insert(0, __file__.rsplit("scripts", 1)[0])
from app.core.geo import haversine_km, move_towards  # noqa: E402
from app.dispatch.route import plan_route  # noqa: E402

# The server's rule, for judging whether an order waited for a good reason. (How far a rider may be, it says itself.)
ASK_AGAIN_AFTER_SECONDS = 60
LAST_ORDER_SECONDS_BEFORE_THE_END = 3.0  # --strict: a slightly higher rate, and time to create and pay the last one
FIRST_OFFER_WITHIN = {"p95": 0.5, "p99": 1.0}  # --strict: seconds from READY

# Live streams. The server says something every 15 s at least, so after more than two silent rounds the connection is dead.
SILENT_SECONDS = 35.0
RECONNECT_SECONDS = 0.5, 8.0  # the first wait and the longest. Each is twice the one before, minus a random part
CATCH_UP_SECONDS = 20.0  # by then a broken stream has to be back. The server looks for messages that got lost every 15 s
RESTART = "the server said that it restarts"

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
    # for --strict
    created_in_time: int | None = None  # before the time was up
    paid_in_time: int | None = None
    first_offer: dict | None = None  # p50, p95, p99 and max in seconds from READY, for orders that found somebody at once
    any_first_offer: dict | None = None  # the same for all orders, also those that had to be looked at again
    unexplained: list = field(default_factory=list)  # orders without a rider at the end, and no reason why
    explained: int = 0
    streams: int = 0  # orders followed live
    streams_opened: int = 0
    streams_without_updates: int = 0  # delivered, but the customer never saw the rider move or an ETA
    streams_broken: int = 0  # broke off without a word, whether they came back or not
    streams_may_break: bool = False
    # and always
    streams_lost: int = 0  # broke off and did not come back in time
    streams_wrong: list = field(default_factory=list)  # what the customer saw last is not how the order stands


def _strictly(o: Outcome) -> list[str]:
    found = []
    for name, count in (("created", o.created_in_time), ("paid", o.paid_in_time)):
        if count != o.expected:
            found.append(f"only {count} of {o.expected} orders were {name} before the {o.duration:.0f} s were up")
    if o.placing_seconds > o.duration + 1:
        found.append(f"placing the orders took {o.placing_seconds:.1f} s instead of {o.duration:.0f} s")
    if o.unexplained:
        found.append(f"{len(o.unexplained)} orders have no rider although somebody was free, first: {o.unexplained[0]}")
    if o.assigned + o.explained + len(o.unexplained) < o.expected:
        found.append(f"{o.expected - o.assigned} orders have no rider at the end, and only {o.explained} of them a known reason")
    for whose, spread in (("orders that found a rider at once", o.first_offer), ("all orders", o.any_first_offer)):
        for share, allowed in FIRST_OFFER_WITHIN.items():
            if spread is None or spread[share] > allowed:
                found.append(f"first offers were too slow, counting {whose}: {share} {spread and spread[share]} s, allowed {allowed} s")
    if not o.streams or o.streams_opened != o.streams or o.streams_without_updates:
        found.append(f"live tracking: {o.streams_opened} of {o.streams} streams opened, {o.streams_without_updates} never showed a moving rider with an ETA")
    if o.streams_broken and not o.streams_may_break:
        found.append(f"live tracking: connections broke off {o.streams_broken} times")
    if o.client_only:
        found.append("--strict needs the server's own view, so it cannot go with --client-only")
    return found


def problems(o: Outcome, strict: bool = False) -> list[str]:
    """Why the run does not count as a success. Empty: it does."""
    found = _strictly(o) if strict else []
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
    if o.streams_lost:
        found.append(f"live tracking: {o.streams_lost} connections broke off and were not back within {CATCH_UP_SECONDS:.0f} s")
    if o.streams_wrong:
        found.append(f"live tracking: {len(o.streams_wrong)} customers saw something else than what is true, first: {o.streams_wrong[0]}")
    if o.crashed:
        found.append(f"{len(o.crashed)} simulator tasks crashed, first: {o.crashed[0]}")
    if not o.client_only and (not o.server_invariants or not o.waiting_checks):
        found.append("the server's own view could not be checked: pass the admin login, or --client-only")
    return found


def spread_ms(values: list[float]) -> dict[str, float] | None:
    """p50, p95, p99 and max, as app/dispatch/timing.spread computes them."""
    if not values:
        return None
    values = sorted(values)
    p95, p99 = (values[min(len(values) - 1, int(len(values) * share))] for share in (0.95, 0.99))
    return {"p50": round(values[len(values) // 2], 1), "p95": round(p95, 1), "p99": round(p99, 1), "max": round(values[-1], 1)}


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
    sent_again: Counter = field(default_factory=Counter)  # see Sim.call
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
    streams: dict = field(default_factory=dict)  # order -> what its customer saw
    interruptions: list = field(default_factory=list)  # of live streams, see Sim.events


class Sim:
    def __init__(self, args: argparse.Namespace, client: httpx.AsyncClient) -> None:
        self.a = args
        self.c = client
        self.pools: list[httpx.AsyncClient] = []  # see main()
        self.behind = 0.0  # seconds: the longest this simulator itself was too busy to do anything
        self.s = Stats()
        self.stop = asyncio.Event()
        self.rng = random.Random(args.seed)
        self.background: list[asyncio.Task] = []
        self.following: list[asyncio.Task] = []  # customers with a live stream

    async def watch_ourselves(self) -> None:
        """If we are late ourselves, the server is not to blame for what looks late."""
        while not self.stop.is_set():
            due = time.perf_counter() + 0.1
            await asyncio.sleep(0.1)
            self.behind = max(self.behind, time.perf_counter() - due)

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
        """One request. With --expect-interruptions, one that dies with its server is sent again until the app has answered."""
        started, wait = time.monotonic(), RECONNECT_SECONDS[0]
        while True:
            r, trouble = None, None
            try:
                pool = self.pools[hash(url) % len(self.pools)] if self.pools else self.c
                r = await pool.request(method, url, **kw)
                if r.status_code >= 500:
                    trouble = f"{r.status_code}:{url.split('/')[2]}"
            except httpx.HTTPError as exc:
                trouble = f"network:{type(exc).__name__}"
            from_the_app = r is not None and "X-Request-ID" in r.headers  # if not, a load balancer says that nobody is there
            if not trouble or from_the_app or not self.a.expect_interruptions or time.monotonic() - started > CATCH_UP_SECONDS:
                break
            self.s.sent_again[trouble] += 1
            await asyncio.sleep(wait * random.uniform(0.5, 1))
            wait = min(2 * wait, RECONNECT_SECONDS[1])
        if trouble:
            self.s.errors[trouble] += 1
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
        feed = asyncio.create_task(self.listen(rider, jobs)) if self.a.listen else None
        while not self.stop.is_set():
            now = time.time()
            if silent_after is not None and now - started > silent_after:
                break  # this rider's phone died: it should go offline after 60 s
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
            if feed is None:
                await self.poll_offers(rider, jobs)
            elif feed.done():
                await feed  # it only ends by itself when something is wrong: let that be seen
            await asyncio.sleep(self.a.poll_interval)
        if feed is not None:
            feed.cancel()

    async def poll_offers(self, rider: dict, jobs: list[dict]) -> None:
        r = await self.call("GET", f"/api/riders/{rider['id']}/offers", headers=self.h(rider))
        if self.expect(r, "offers"):
            await self.answer(rider, jobs, r.json()["offers"])

    async def events(self, path: str, person: dict) -> AsyncIterator[dict]:
        """A live stream, followed like a browser does it: it is only over when the server says so, or when we have seen enough.

        Everything else is an interruption: the server restarts, the connection breaks, or it closes without a word. Then we
        come back, after longer and longer waits and not all at the same moment. The first event of the new connection says
        how things stand now, so there is nothing to catch up on, and the interruption is over when it arrives."""
        gap, wait = None, RECONNECT_SECONDS[0]
        try:
            while True:
                why = "closed without a word"
                try:
                    async with contextlib.aclosing(self.connection(path, person)) as events:
                        async for event in events:
                            if event["type"] != "closed":
                                if gap:
                                    gap["back_after"] = time.monotonic() - gap["since"]
                                gap, wait = None, RECONNECT_SECONDS[0]
                            yield event
                            if event.get("reason") == "opened_elsewhere":
                                return
                            if event.get("reason") == "restarting":
                                why = RESTART
                except httpx.HTTPStatusError as exc:
                    status = exc.response.status_code
                    if status < 500 and status != 429:  # asking again would not change that
                        self.s.errors[f"stream:{status}"] += 1
                        return
                    why = f"answered {status}"
                except httpx.HTTPError as exc:
                    why = type(exc).__name__
                if gap is None:
                    gap = {"stream": path, "why": why, "since": time.monotonic(), "back_after": None, "gave_up_after": None}
                    self.s.interruptions.append(gap)
                await asyncio.sleep(wait * random.uniform(0.5, 1))
                wait = min(2 * wait, RECONNECT_SECONDS[1])
        finally:
            if gap:
                gap["gave_up_after"] = time.monotonic() - gap["since"]

    async def connection(self, path: str, person: dict) -> AsyncIterator[dict]:
        """The events of one connection, until it ends."""
        async with self.c.stream("GET", path, headers=self.h(person), timeout=httpx.Timeout(30, read=SILENT_SECONDS)) as r:
            r.raise_for_status()
            data = ""
            async for line in r.aiter_lines():
                if line.startswith("data: "):
                    data = line[6:]
                elif not line and data:  # an event is complete with the empty line after it. Half of one does not count
                    yield json.loads(data)
                    data = ""

    def interruptions(self) -> dict:
        """Of all live streams: how they ended, and whether they came back in time."""
        came_back, too_late = [], 0
        for gap in self.s.interruptions:
            if gap["back_after"] is not None and gap["back_after"] <= CATCH_UP_SECONDS:
                came_back.append(gap["back_after"])
            elif (gap["back_after"] or gap["gave_up_after"] or 0) > CATCH_UP_SECONDS:
                too_late += 1
        total = len(self.s.interruptions)
        return {"total": total, "why": dict(Counter(gap["why"] for gap in self.s.interruptions)), "recovered": len(came_back), "not_recovered": too_late,
                "still_reconnecting_when_we_stopped": total - len(came_back) - too_late, "longest_seconds": round(max(came_back), 2) if came_back else None}

    async def listen(self, rider: dict, jobs: list[dict]) -> None:
        """The rider's live feed: offers arrive the moment they are made, and nobody has to ask."""
        async with contextlib.aclosing(self.events(f"/api/riders/{rider['id']}/stream", rider)) as events:
            async for event in events:
                await self.answer(rider, jobs, event["offers"] if event["type"] == "connected" else [event] if event["type"] == "offer" else [])

    async def answer(self, rider: dict, jobs: list[dict], offers: list[dict]) -> None:
        for offer in offers:
            if offer["offer_id"] in rider.setdefault("seen", set()):
                continue
            rider["seen"].add(offer["offer_id"])
            if self.rng.random() > self.a.accept_prob:
                self.s.offers_ignored += 1  # let it time out; the order must move to someone else
                self.s.let_go[offer["order_id"], rider["id"]] = time.time()
                continue
            url = f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept"
            answers = await asyncio.gather(*[self.call("POST", url, headers=self.h(rider)) for _ in range(self.a.race_accepts)])
            answers = [res for res in answers if res is not None and res.status_code < 500]  # call() has counted the others
            refused = [res.json().get("error", {}).get("code", res.status_code) for res in answers if res.status_code != 200]
            for code in refused:
                self.s.accepts_lost[code] += 1
                if code not in EXPECTED_REFUSALS:
                    self.s.errors[f"accept:{code}"] += 1
            won = len(answers) - len(refused)
            if not won and self.a.expect_interruptions and "OFFER_ALREADY_ACCEPTED" in refused:
                won = 1  # the order is ours, and the server died before it could say so
            for _ in range(won):  # twice would be a mistake of the server, and has to show
                self.took(rider, jobs, offer)

    def took(self, rider: dict, jobs: list[dict], offer: dict) -> None:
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
            waiting, ours = {}, {order_id for order_id, _ in self.s.order_ids}  # what others left on this server says nothing about this run
            for o in orders:
                if o["id"] in ours and o["status"] == "READY" and not o["rider_id"] and not o["has_open_offer"]:
                    waited = now - datetime.fromisoformat(o["ready_at"]).timestamp()
                    if waited > 2:
                        waiting[o["id"]] = (o, waited)
            self.s.waiting_samples += len(waiting)
            for order_id, (o, waited) in waiting.items():
                here = (o["pickup"]["lat"], o["pickup"]["lng"])
                could = [r for r in free if self.could_take(o, here, r, now)]
                suspicious[order_id] = suspicious[order_id] + 1 if could else 0
                if suspicious[order_id] == 3:
                    self.s.needless_waits.append({"order_id": order_id, "waited_seconds": round(waited, 1), "free_riders_in_range": len(could)})
            for order_id in set(suspicious) - set(waiting):
                del suspicious[order_id]

    def could_take(self, order: dict, here: tuple[float, float], rider: dict, now: float) -> bool:
        """A free rider of the right fleet, close enough, who was not asked about this order a moment ago."""
        return (
            rider["fleet"] in (None, order["fleet"])
            and haversine_km(*here, rider["lat"], rider["lng"]) <= order["reach_km"]
            and now - self.s.let_go.get((order["id"], rider["id"]), 0) > ASK_AGAIN_AFTER_SECONDS + 2
        )

    async def why_without_a_rider(self) -> tuple[list[str], list[str]]:
        """At the very end: the orders nobody has. (reasons, orders without a good reason)"""
        if not self.admin:
            return [], []
        views = await asyncio.gather(*[self.call("GET", f"/api/ops/{v}", headers=self.admin) for v in ("orders?limit=2000", "riders")])
        if any(v is None or v.status_code != 200 for v in views):
            return [], []
        orders, riders, now = views[0].json()["orders"], views[1].json()["riders"], time.time()
        free = [r for r in riders if r["active_orders"] + r["open_offers"] < r["capacity"]]
        mine, reasons, unexplained = {order_id for order_id, _ in self.s.order_ids}, [], []
        for o in orders:
            if o["id"] not in mine or o["rider_id"]:
                continue
            could = [r for r in free if self.could_take(o, (o["pickup"]["lat"], o["pickup"]["lng"]), r, now)]
            if o["status"] != "READY":
                unexplained.append(f"{o['id']}: still {o['status']}")
            elif o["has_open_offer"]:
                reasons.append(f"{o['id']}: a rider is deciding about it")
            elif not could:
                reasons.append(f"{o['id']}: every rider within {o['reach_km']:g} km is full, or let it go less than a minute ago")
            else:
                unexplained.append(f"{o['id']}: {len(could)} free riders within {o['reach_km']:g} km")
        return reasons, unexplained

    async def timelines(self) -> list[dict]:
        """One row per order, from the server's own history of it."""
        gate = asyncio.Semaphore(20)

        async def row(order_id: str, customer: dict) -> dict:
            async with gate:
                r = await self.call("GET", f"/api/orders/{order_id}/events", headers=self.h(customer))
            events = r.json()["events"] if self.expect(r, "timeline") else []
            at = {name: next((datetime.fromisoformat(e["created_at"]).timestamp() for e in events if test(e)), None) for name, test in (
                ("ready", lambda e: e["to_status"] == "READY"), ("offer", lambda e: e["type"] == "offer_created"), ("rider", lambda e: e["type"] == "rider_assigned"))}  # fmt: skip
            offers = [e["data"] for e in events if e["type"] == "offer_created"]

            def after_ready(name: str) -> float | None:
                return round(at[name] - at["ready"], 3) if at[name] and at["ready"] else None

            return {"order": order_id[:8], "first_offer_s": after_ready("offer"), "assigned_s": after_ready("rider"), "offers": len(offers),
                    "searches_until_first_offer": offers[0]["attempt"] if offers else None,
                    "batched": bool(offers and offers[-1]["batched"]), "surge": offers[-1]["surge"]["level"] if offers else None}  # fmt: skip

        return list(await asyncio.gather(*[row(*item) for item in self.s.order_ids]))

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
            self.following.append(asyncio.create_task(self.watch(order["id"], customer)))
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
        seen = self.s.streams[order_id] = {"opened": False, "moves_with_eta": 0, "last_status": None}
        async with contextlib.aclosing(self.events(f"/api/orders/{order_id}/track", customer)) as events:
            async for event in events:
                self.s.sse_events[event["type"]] += 1
                seen["opened"], seen["last_status"] = True, event.get("status", seen["last_status"])
                if event["type"] == "location" and event.get("eta_seconds") is not None:
                    self.s.sse_etas.append(event["eta_seconds"])
                    seen["moves_with_eta"] += 1
                if event.get("status") in ("DELIVERED", "CANCELLED"):
                    return

    async def wrong_at_the_end(self) -> list[str]:
        """The riders have stopped, so nothing changes any more: what a customer saw last has to be how the order stands. Whoever
        missed a message, or whose stream is just coming back, gets a moment for it."""
        followed = [(order_id, customer) for order_id, customer in self.s.order_ids if order_id in self.s.streams]
        deadline = time.monotonic() + CATCH_UP_SECONDS
        while True:
            wrong = []
            for order_id, customer in followed:
                r = await self.call("GET", f"/api/orders/{order_id}", headers=self.h(customer))
                stands, saw = r.json()["status"] if self.expect(r, "read back") else "unknown", self.s.streams[order_id]["last_status"]
                if saw != stands:
                    wrong.append(f"{order_id}: the customer saw {saw}, and it is {stands}")
            coming_back = any(gap["back_after"] is None and gap["gave_up_after"] is None for gap in self.s.interruptions)
            if not (wrong or coming_back) or time.monotonic() > deadline:
                return wrong
            await asyncio.sleep(0.5)

    # ---------- run ----------

    async def run(self) -> int:
        a = self.a
        near = {"lat": a.lat, "lng": a.lng}
        r = await self.c.post("/api/eval/actors", json={"riders": a.riders, "restaurants": a.restaurants, "customers": a.customers,
                                                        "near": near, "rider_capacity": a.capacity, "radius_km": a.radius_km, "details": True})
        r.raise_for_status()
        actors = r.json()
        r = await self.c.post("/api/auth/login", json={"email": a.admin_email, "password": a.admin_password})
        self.admin = {"Authorization": f"Bearer {r.json()['access_token']}"} if r.status_code == 200 else None
        if self.admin:
            self.background.append(asyncio.create_task(self.watch_waiting_orders()))
        else:
            print("no admin login: only the client side can be checked")
        print(f"created {a.riders} riders, {a.restaurants} restaurants, {a.customers} customers near {a.lat},{a.lng}")

        self.background.append(asyncio.create_task(self.watch_ourselves()))
        self.started_cpu = (time.process_time(), time.perf_counter())
        dropouts = set(self.rng.sample(range(a.riders), min(a.dropouts, a.riders)))
        riders = [asyncio.create_task(self.rider(rd, self.rng.uniform(20, 40) if i in dropouts else None))
                  for i, rd in enumerate(actors["riders"])]
        await asyncio.sleep(a.ping_interval + 0.5)

        started = time.time()
        # --strict counts what is created and paid when the time is up, so the last order has to come a little before that.
        gap = (a.duration - (LAST_ORDER_SECONDS_BEFORE_THE_END if a.strict else 0)) / max(a.orders, 1)
        orders = []
        for i in range(a.orders):
            orders.append(asyncio.create_task(self.order(self.rng.choice(actors["customers"]), self.rng.choice(actors["restaurants"]), i % max(1, a.orders // a.watch) == 0)))
            await asyncio.sleep(max(0.0, started + (i + 1) * gap - time.time()))
        self.placing_seconds = time.time() - started
        await asyncio.sleep(max(0.0, started + a.duration - time.time()))
        self.at_the_end_of_duration = self.progress()
        self.cpu_share = (time.process_time() - self.started_cpu[0]) / (time.perf_counter() - self.started_cpu[1])
        await self.finish("order", orders)
        print(f"{a.orders} orders placed in {self.placing_seconds:.1f} s; draining for up to {a.drain} s ...")

        deadline = time.time() + a.drain
        while time.time() < deadline and self.s.delivered < self.s.ready:  # noqa: ASYNC110 - polling shared counters
            await asyncio.sleep(1)
        self.reasons, self.unexplained = await self.why_without_a_rider()
        self.stop.set()
        await self.finish("rider", riders)
        self.wrong = await self.wrong_at_the_end()
        for stream in self.following:
            stream.cancel()
        await self.finish("watcher", [*self.following, *self.background])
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

        r = await self.call("GET", "/api/ops/dispatch", headers=self.admin) if self.admin else None
        speed = r.json() if r is not None and r.status_code == 200 else {}
        speed.pop("queue", None)
        rows = await self.timelines()
        # Measured from our side as well, with the server's names and units: milliseconds, and "found at once" meaning the
        # offer came from the order's first search. Both spreads, because the second one is what customers get.
        firsts = [(row["first_offer_s"] * 1000, row["searches_until_first_offer"]) for row in rows if row["first_offer_s"] is not None]
        client = {
            "first_offers": len(firsts),
            "found_at_once": sum(searches == 1 for _, searches in firsts),
            "needed_another_search": sum(searches != 1 for _, searches in firsts),
            "later_than_a_second": sum(ms > 1000 for ms, _ in firsts),
            "never_offered": len(rows) - len(firsts),
            "ready_to_first_offer_ms": spread_ms([ms for ms, searches in firsts if searches == 1]),
            "all_first_offers_ms": spread_ms([ms for ms, _ in firsts]),
            "ready_to_assigned_ms": spread_ms([seconds * 1000 for seconds in s.assigned_after]),
        }

        # Judged by our own orders. The server's numbers cover its last thousand first offers, so on a server that others
        # use too (or that ran something else before) they include orders that are not ours.
        def in_seconds(name: str) -> dict | None:
            return {share: ms / 1000 for share, ms in client[name].items()} if client[name] else None

        streams = self.interruptions()
        assigned = sum(1 for v in server_assignment.values() if v)
        found = problems(Outcome(
            expected=self.a.orders, created=s.created, paid=s.paid, ready=s.ready, checked=len(server_assignment), assigned=assigned,
            placing_seconds=self.placing_seconds, duration=self.a.duration, min_assigned=self.a.min_assigned,
            double=len(double), mismatched=len(mismatched), over_capacity=len(over), errors=dict(s.errors), crashed=s.crashed,
            server_invariants=server_inv, waiting_checks=s.waiting_checks, needless_waits=len(s.needless_waits),
            client_only=self.a.client_only,
            created_in_time=self.at_the_end_of_duration["created"], paid_in_time=self.at_the_end_of_duration["paid"],
            first_offer=in_seconds("ready_to_first_offer_ms"), any_first_offer=in_seconds("all_first_offers_ms"),
            unexplained=self.unexplained, explained=len(self.reasons), streams=len(s.streams), streams_opened=sum(x["opened"] for x in s.streams.values()),
            streams_without_updates=sum(x["last_status"] == "DELIVERED" and not x["moves_with_eta"] for x in s.streams.values()),
            streams_broken=streams["total"] - streams["why"].get(RESTART, 0), streams_may_break=self.a.expect_interruptions, streams_lost=streams["not_recovered"], streams_wrong=self.wrong,
        ), self.a.strict)
        report = {
            "passed": not found,
            "strict": self.a.strict,
            "problems": found,
            "scenario": {k: getattr(self.a, k) for k in ("riders", "orders", "duration", "drain", "restaurants", "customers", "capacity", "accept_prob",
                                                         "race_accepts", "dropouts", "speed_kmh", "ping_interval", "poll_interval", "listen", "expect_interruptions", "seed")},
            f"after_{self.a.duration:.0f}_seconds": self.at_the_end_of_duration,
            "after_the_extra_time": {"created": s.created, "paid": s.paid, "ready": s.ready, "assigned": assigned, "picked_up": s.picked, "delivered": s.delivered},
            "accepts": {"won": s.accepts_won, "rejected_by_code": dict(s.accepts_lost), "offers_ignored_on_purpose": s.offers_ignored},
            # The same numbers by the same names: for our orders, as we saw them (--strict judges these), and for the
            # server's last thousand first offers, whoever ordered (GET /api/ops/dispatch).
            "dispatch_ms": {"server": speed or None, "client": client},
            "without_a_rider_at_the_end": {"explained": self.reasons, "unexplained": self.unexplained},
            "bonus": {"batched_orders": sum(row["batched"] for row in rows), "orders_by_surge_level": dict(Counter(row["surge"] for row in rows if row["surge"]))},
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
            "live_tracking": {"streams": len(s.streams), "opened": sum(x["opened"] for x in s.streams.values()), "interruptions": streams,
                              "customers_who_saw_a_wrong_status_at_the_end": self.wrong, "events_by_type": dict(s.sse_events), "eta_samples": len(s.sse_etas),
                              "eta_range_seconds": [min(s.sse_etas), max(s.sse_etas)] if s.sse_etas else None},
            "simulator": {"share_of_a_cpu_core": round(self.cpu_share, 2), "longest_stall_seconds": round(self.behind, 2)},
            "errors": dict(s.errors),
            "sent_again_after_a_server_died": dict(s.sent_again),
            "crashed": s.crashed,
            "server_overview": {k: overview.get(k) for k in ("orders_by_status", "riders_online", "offers_by_outcome", "avg_seconds_ready_to_assigned")},
        }
        print(json.dumps(report, indent=2))
        if self.a.report:
            await asyncio.to_thread(_write_json, self.a.report, {**report, "orders": rows})
        for problem in found:
            print("FAIL:", problem)
        if not found:
            print(f"\nPASS: all {self.a.orders} orders created, paid and ready; zero double assignment; no rider over capacity")
            print("PASS: no order waited while a free rider was in range" if self.admin else "NOT CHECKED: the server's own view")
            print(f"PASS: all {len(s.streams)} customers who were followed live know how their order stands; {streams['recovered']} interruptions recovered")
            if s.sent_again:
                print(f"PASS: {s.sent_again.total()} requests that died with a server were sent again, and nothing happened twice")
        if offers := client["all_first_offers_ms"]:
            print(f"First offers after READY, all {len(firsts)}: p50 {offers['p50']} ms, p95 {offers['p95']} ms, p99 {offers['p99']} ms, max {offers['max']} ms.",
                  f"{client['needed_another_search']} needed another search, {client['later_than_a_second']} took over a second, {client['never_offered']} orders had none")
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
    p.add_argument("--strict", action="store_true", help="forgive nothing (see above)")
    p.add_argument("--expect-interruptions", action="store_true", help="a server is killed on purpose: live streams may break off, and requests are sent again")
    p.add_argument("--listen", action="store_true", help="riders follow their live feed instead of polling for offers")
    p.add_argument("--client-only", action="store_true", help="pass without the checks that need an admin login")
    p.add_argument("--pools", type=int, default=25, help="connection pools of the simulator")
    p.add_argument("--report", default="sim-report.json")
    p.add_argument("--admin-email", default=os.environ.get("ADMIN_EMAIL", "admin@tomato.local"))
    p.add_argument("--admin-password", default=os.environ.get("ADMIN_PASSWORD", "admin-password-change-me"))
    args = p.parse_args()
    limits = httpx.Limits(max_connections=400, max_keepalive_connections=200)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=30, limits=limits) as client:
        sim = Sim(args, client)
        # One pool of hundreds of connections is searched from end to end for every request, which cost more than sending
        # it: orders were seconds late because of us. Many small pools do not have that.
        async with contextlib.AsyncExitStack() as stack:
            for _ in range(args.pools):
                sim.pools.append(await stack.enter_async_context(httpx.AsyncClient(base_url=args.base_url, timeout=30)))
            return await sim.run()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
