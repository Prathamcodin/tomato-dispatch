"""A test city: one district for one evening, over in a few seconds. It answers what no load test can: who waits how long
when riders are short, and would another rule do better?

Riders ride as fast as the ETA assumes and need as long for a handover. Who is offered what is decided by the code that
runs in production (app/dispatch/scoring.py and route.py): tests/test_lab.py asks the real engine the same questions and
compares the answers. Everything random comes from the seed, so every rule gets exactly the same evening: the same
orders, the same riders, and the same ones who let an offer go.

  python scripts/lab.py                   the rules against each other, on four kinds of evening
  python scripts/lab.py --cities          a rush in eleven different cities
  python scripts/lab.py --eta             how wrong the ETA is as long as nobody has the order
  python scripts/lab.py --replay FILE     one rush evening under the old and the new rule, for the page /evening

"Extra wait" is what a customer waits for a finished meal beyond what cannot be helped: from READY to the door, without
the ride itself and the two handovers."""

import argparse
import heapq
import json
import math
import os
import random
import statistics
import sys
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("ENVIRONMENT", "test")

from app.core.config import settings  # noqa: E402
from app.core.geo import offset_point  # noqa: E402
from app.dispatch import scoring  # noqa: E402
from app.dispatch.engine import reach_km, retry_delay  # noqa: E402
from app.dispatch.route import Point, Stop, km, plan_route  # noqa: E402
from app.tracking.eta import HANDOVER_SECONDS, compute_eta  # noqa: E402
from app.tracking.usual import LAST_DELIVERIES, RECENT_SECONDS, extra_seconds, usual  # noqa: E402

CENTER: Point = (12.9716, 77.5946)
FAR = 1e9


@dataclass(frozen=True)
class Rule:
    """How the orders that wait for a rider are chosen from. `now` is what production does."""

    seconds_per_km: float = scoring.WAITING_SECONDS_PER_KM  # so much waiting counts as 1 km
    bags: int = 2  # orders one rider may carry
    match_every: float = 0  # collect for so many seconds, then match all orders and riders together (cheapest_pairs)


RULES = {
    "now: 5 minutes = 1 km": Rule(),
    "before: 10 seconds = 1 km": Rule(seconds_per_km=10),
    "always the oldest order": Rule(seconds_per_km=1e-6),
    "always the nearest order": Rule(seconds_per_km=FAR),
    "one order per rider": Rule(bags=1),
    "all together, every 15 s": Rule(match_every=15),
    "all together, every 60 s": Rule(match_every=60),
}


@dataclass(frozen=True)
class Place:
    riders: int = 60
    kitchens: int = 30
    radius_km: float = 4.0
    ride_km: float = 3.0  # from the kitchen to the customer, on average
    kmh: float = settings.default_speed_kmh
    answers: float = 0.85  # of the offers; the others run out after 30 s


# (hours, orders per hour and rider)
Evening = tuple[tuple[float, float], ...]
EVENINGS: dict[str, Evening] = {
    "calm": ((1.5, 2.2),),
    "busy": ((2.5, 3.4),),
    "rush": ((0.5, 2.2), (1.5, 4.3), (0.75, 2.2)),
    "heavy rush": ((0.5, 2.2), (2.0, 5.2), (0.75, 2.0)),
}


def rush_of(rate: float) -> Evening:
    return ((0.5, 2.2), (1.5, rate), (0.75, 2.2))


# Each city with a rush that is as much too much for it as the others are for theirs.
CITIES: dict[str, tuple[Place, Evening]] = {
    "as above": (Place(), EVENINGS["rush"]),
    "small (2.5 km)": (Place(radius_km=2.5), EVENINGS["rush"]),
    "wide (8 km)": (Place(radius_km=8.0), rush_of(3.4)),
    "30 riders": (Place(riders=30, kitchens=20), EVENINGS["rush"]),
    "10 kitchens": (Place(kitchens=10), EVENINGS["rush"]),
    "slow traffic (13 km/h)": (Place(kmh=13), rush_of(3.2)),
    "fast traffic (28 km/h)": (Place(kmh=28), rush_of(5.4)),
    "every offer is answered": (Place(answers=1.0), EVENINGS["rush"]),
    "a third is ignored": (Place(answers=0.65), EVENINGS["rush"]),
    "short rides (1.8 km)": (Place(ride_km=1.8), rush_of(5.6)),
    "long rides (4.5 km)": (Place(ride_km=4.5), rush_of(3.2)),
}


@dataclass(eq=False)
class Order:
    id: int
    pickup: Point
    drop: Point
    ready: float
    status: str = "READY"
    rider: "Rider | None" = None
    asking: "Rider | None" = None
    assigned: float | None = None
    picked: float | None = None
    delivered: float | None = None
    attempts: int = 0
    offers: int = 0
    reach: float | None = None
    let_go: dict[int, float] = field(default_factory=dict)  # rider -> when they were asked

    def state(self) -> dict:
        """The same as dispatch and the ETA see it."""
        return {"id": str(self.id), "status": self.status, "assigned_at": self.assigned, "ready_at": self.ready,
                "rider_id": str(self.rider.id) if self.rider else None,
                "pickup_lat": self.pickup[0], "pickup_lng": self.pickup[1], "dropoff_lat": self.drop[0], "dropoff_lng": self.drop[1]}  # fmt: skip


@dataclass(eq=False)
class Rider:
    id: int
    at: Point
    bags: int
    orders: list[Order] = field(default_factory=list)
    asked: list[Order] = field(default_factory=list)  # their open offers
    leg: tuple[float, float, Stop] | None = None  # riding since, until, and where to
    busy: bool = False  # handing something over
    plan: int = 0  # goes up with every change of plan, so that an old arrival does not count
    km: float = 0.0
    empty_km: float = 0.0  # of them on the way to food, with nothing in the bag
    track: list[tuple[float, Point, int]] = field(default_factory=list)  # when, where, and with how many meals they went on

    @property
    def meals(self) -> int:
        return sum(order.status == "PICKED_UP" for order in self.orders)

    @property
    def free(self) -> int:
        return self.bags - len(self.orders) - len(self.asked)

    def carried(self) -> list[dict]:
        return [order.state() for order in (*self.orders, *self.asked)]

    def here(self, now: float) -> Point:
        if self.leg is None:
            return self.at
        since, until, stop = self.leg
        share = min(1.0, (now - since) / (until - since)) if until > since else 1.0
        return self.at[0] + (stop.point[0] - self.at[0]) * share, self.at[1] + (stop.point[1] - self.at[1]) * share


def cheapest_pairs(cost: list[list[float]]) -> list[tuple[int, int]]:
    """The assignment problem, solved by Kuhn and Munkres ("the Hungarian method"): a column of its own for each row (or the
    other way round, if there are fewer columns), and all together as cheap as possible. In cubic time, with potentials."""
    if len(cost) > len(cost[0]):
        return [(row, column) for column, row in cheapest_pairs([list(column) for column in zip(*cost, strict=True)])]
    rows, columns = len(cost), len(cost[0])
    row_price, column_price = [0.0] * (rows + 1), [0.0] * (columns + 1)
    owner = [0] * (columns + 1)  # of each column; 0 is nobody, and column 0 is where the search for a row starts
    for row in range(1, rows + 1):
        owner[0], column = row, 0
        cheapest, before, seen = [math.inf] * (columns + 1), [0] * (columns + 1), [False] * (columns + 1)
        while owner[column]:
            seen[column] = True
            here, step, following = owner[column], math.inf, 0
            for other in range(1, columns + 1):
                if not seen[other]:
                    price = cost[here - 1][other - 1] - row_price[here] - column_price[other]
                    if price < cheapest[other]:
                        cheapest[other], before[other] = price, column
                    if cheapest[other] < step:
                        step, following = cheapest[other], other
            for other in range(columns + 1):
                if seen[other]:
                    row_price[owner[other]] += step
                    column_price[other] -= step
                else:
                    cheapest[other] -= step
            column = following
        while column:  # everybody on the way moves over by one
            owner[column] = owner[before[column]]
            column = before[column]
    return [(owner[column] - 1, column - 1) for column in range(1, columns + 1) if owner[column]]


class City:
    def __init__(self, seed: int, rule: Rule, evening: Evening, place: Place | None = None) -> None:
        self.seed, self.rule, self.place = seed, rule, place or Place()
        self.now, self.events, self.count = 0.0, [], 0
        self.waiting: dict[int, Order] = {}  # food is ready, and nobody has it or is being asked
        rng, spot = random.Random(seed), self.place
        self.km_per_second = spot.kmh / settings.road_factor / 3600

        def near(point: Point, km_away: float) -> Point:
            return offset_point(*point, km_away * math.sqrt(rng.random()), rng.uniform(0, 360))

        streets = [near(CENTER, spot.radius_km * 0.7) for _ in range(5)]  # where restaurants stand side by side
        self.kitchens = [
            near(rng.choice(streets), 0.6 if rng.random() < 0.7 else spot.radius_km) if rng.random() < 0.7 else near(CENTER, spot.radius_km)
            for _ in range(spot.kitchens)
        ]
        self.riders = [Rider(i, near(CENTER, spot.radius_km), rule.bags) for i in range(spot.riders)]
        self.orders = list(self._orders(rng, evening))
        for order in self.orders:
            self.at(order.ready, self.search, order)

    def _orders(self, rng: random.Random, evening: Evening) -> Iterator[Order]:
        clock, begins = 0.0, 0.0
        number = 0
        for hours, per_rider in evening:
            ends, clock = begins + hours * 3600, begins
            while (clock := clock + rng.expovariate(per_rider * self.place.riders / 3600)) < ends:
                kitchen, away = rng.choice(self.kitchens), rng.gammavariate(3.2, self.place.ride_km / 3.2)
                yield Order(number, kitchen, offset_point(*kitchen, min(7.0, max(0.4, away)), rng.uniform(0, 360)), clock)
                number += 1
            begins = ends

    # ---------- time

    def at(self, when: float, what: Callable[..., object], *whom: object) -> None:
        self.count += 1  # what was planned first happens first
        heapq.heappush(self.events, (when, self.count, what, whom))

    def run(self) -> "City":
        # The rule is a number in the production code, so that is where it is changed.
        saved, scoring.WAITING_SECONDS_PER_KM = scoring.WAITING_SECONDS_PER_KM, self.rule.seconds_per_km
        try:
            if self.rule.match_every:
                self.at(self.rule.match_every, self.match_everybody)
            while self.events:
                self.now, _, what, whom = heapq.heappop(self.events)
                what(*whom)
        finally:
            scoring.WAITING_SECONDS_PER_KM = saved
        return self

    # ---------- riding

    def ride(self, rider: Rider) -> None:
        """To the first stop of the plan, the one that the ETA and the rider's app go by."""
        if rider.busy:
            return  # they look at the plan again when they are done
        self._rode(rider, rider.here(self.now))
        rider.leg, rider.plan = None, rider.plan + 1
        here = rider.at
        if rider.orders:
            stop = plan_route(here, [order.state() for order in rider.orders])[0]
            arrives = self.now + km(here, stop.point) / self.km_per_second
            rider.leg = (self.now, arrives, stop)
            self.at(arrives, self.arrive, rider, rider.plan)

    def _rode(self, rider: Rider, to: Point) -> None:
        distance = km(rider.at, to)
        rider.km += distance
        rider.empty_km += 0 if rider.track and rider.track[-1][2] else distance
        rider.at = to
        rider.track.append((self.now, to, rider.meals))

    def arrive(self, rider: Rider, plan: int) -> None:
        if plan != rider.plan or rider.leg is None:
            return
        stop = rider.leg[2]
        self._rode(rider, stop.point)
        rider.leg, rider.busy = None, True
        self.at(self.now + HANDOVER_SECONDS, self.leave, rider, stop)

    def leave(self, rider: Rider, stop: Stop) -> None:
        rider.busy = False
        order = next(order for order in rider.orders if str(order.id) == stop.order_id)
        if stop.kind == "pickup":
            order.status, order.picked = "PICKED_UP", self.now
        else:
            order.status, order.delivered = "DELIVERED", self.now
            rider.orders.remove(order)
        self.ride(rider)
        if stop.kind == "drop":
            self.find_work(rider)

    # ---------- offers

    def offer(self, order: Order, rider: Rider) -> None:
        self.waiting.pop(order.id, None)
        order.asking, order.offers = rider, order.offers + 1
        rider.asked.append(order)
        # The same rider gives the same answer to the same offer, whatever the rule.
        chance = random.Random(f"{self.seed} {order.id} {rider.id} {order.offers}")
        if chance.random() < self.place.answers:
            self.at(self.now + chance.uniform(2, 12), self.accept, order, rider)
        else:
            self.at(self.now + settings.offer_timeout_seconds, self.expire, order, rider, self.now)

    def accept(self, order: Order, rider: Rider) -> None:
        rider.asked.remove(order)
        order.asking, order.rider, order.assigned = None, rider, self.now
        rider.orders.append(order)
        self.ride(rider)

    def expire(self, order: Order, rider: Rider, asked_at: float) -> None:
        rider.asked.remove(order)
        order.asking, order.let_go[rider.id] = None, asked_at
        self.search(order)
        self.find_work(rider)

    # ---------- the decisions of the engine (app/dispatch/engine.py), without its locks

    def _may_ask(self, order: Order, rider: Rider) -> bool:
        return self.now - order.let_go.get(rider.id, -FAR) > settings.rider_reoffer_cooldown_seconds

    def decide(self, order: Order) -> tuple[Order, Rider] | None:
        """Who is asked, and for which order: this one, or one that needs the same rider more."""
        around = [(km(rider.here(self.now), order.pickup), rider) for rider in self.riders if rider.free > 0]
        supply = sum(distance <= scoring.SURGE_AREA_KM for distance, _ in around)
        demand = sum(km(other.pickup, order.pickup) <= scoring.SURGE_AREA_KM for other in self.waiting.values())
        surge = scoring.surge_level(demand, supply)
        order.reach, order.attempts = reach_km(surge.level), order.attempts + 1

        def score(who: Rider, distance: float, what: Order) -> float:
            return scoring.score_candidate(str(who.id), who.here(self.now), distance, who.carried(), what.state(), surge).score

        usable = [(score(r, d, order), r.id, r) for d, r in around if d <= order.reach and self._may_ask(order, r)]
        if not usable:
            return None
        best, _, rider = min(usable)
        chosen, needs = order, scoring.rank(best, self.now - order.ready)
        for other in self.waiting.values():
            distance = km(rider.here(self.now), other.pickup)
            if other is order or not other.attempts or distance > (other.reach or reach_km("normal")) or not self._may_ask(other, rider):
                continue
            if (place := scoring.rank(score(rider, distance, other), self.now - other.ready)) < needs:
                chosen, needs = other, place
        return chosen, rider

    def search(self, order: Order) -> None:
        if order.rider or order.asking:
            return
        self.waiting[order.id] = order
        if self.rule.match_every:
            return
        found = self.decide(order)
        if found is None:
            self.at(self.now + retry_delay(order.attempts, self.now - order.ready), self.retry, order, order.attempts)
            return
        self.offer(*found)
        if found[0] is not order:
            self.at(self.now + 0.1, self.search, order)

    def retry(self, order: Order, attempts: int) -> None:
        if order.attempts == attempts:  # otherwise somebody has looked at it in the meantime
            self.search(order)

    def find_work(self, rider: Rider) -> None:
        """A rider can take another order: is anybody waiting for them?"""
        if rider.free <= 0 or self.rule.match_every:
            return
        here = rider.here(self.now)
        near = [(km(here, order.pickup), order) for order in self.waiting.values() if order.attempts and self._may_ask(order, rider)]
        near = [(d, order) for d, order in near if d <= (order.reach or reach_km("normal"))]
        for _, order in sorted(near, key=lambda found: scoring.rank(found[0], self.now - found[1].ready))[:10]:
            if rider.free <= 0:
                return
            self.search(order)

    def match_everybody(self) -> None:
        """Not what we do, but what the research on food delivery does: collect for a while, then find the cheapest pairs of all
        waiting orders and all riders with room together (each rider gets one more order per round)."""
        orders, riders = list(self.waiting.values()), [rider for rider in self.riders if rider.free > 0]
        if orders and riders:
            surge, spots = scoring.surge_level(len(orders), len(riders)), [rider.here(self.now) for rider in riders]
            carried = [rider.carried() for rider in riders]

            def cost(order: Order, i: int) -> float:
                distance = km(spots[i], order.pickup)
                if distance > reach_km(surge.level) or not self._may_ask(order, riders[i]):
                    return FAR
                candidate = scoring.score_candidate(str(riders[i].id), spots[i], distance, carried[i], order.state(), surge)
                return scoring.rank(candidate.score, self.now - order.ready)

            table = [[cost(order, i) for i in range(len(riders))] for order in orders]
            for row, column in cheapest_pairs(table):
                if table[row][column] < FAR:
                    self.offer(orders[row], riders[column])
        if any(order.delivered is None for order in self.orders):
            self.at(self.now + self.rule.match_every, self.match_everybody)

    # ---------- how it went

    def extra_minutes(self, order: Order) -> float:
        """What this customer waited beyond the ride and the two handovers."""
        assert order.delivered is not None
        ride = km(order.pickup, order.drop) / self.km_per_second
        return (order.delivered - order.ready - ride - 2 * HANDOVER_SECONDS) / 60

    def report(self) -> dict[str, float]:
        extra = sorted(self.extra_minutes(order) for order in self.orders)
        remote = sorted(self.kitchens, key=lambda k: -sum(sorted(km(k, other) for other in self.kitchens)[1:11]))
        edge = set(remote[: max(1, len(remote) // 7)])
        there = [self.extra_minutes(order) for order in self.orders if order.pickup in edge]
        return {
            "orders": len(self.orders),
            "extra_wait": statistics.mean(extra),
            "extra_wait_p95": extra[int(len(extra) * 0.95)],
            "extra_wait_longest": extra[-1],
            "extra_wait_at_the_edge": statistics.mean(there) if there else 0.0,
            "km_per_order": sum(rider.km for rider in self.riders) / len(self.orders),
            "empty_km_per_order": sum(rider.empty_km for rider in self.riders) / len(self.orders),
            "over_45_minutes": sum((o.delivered or 0) - o.ready > 45 * 60 for o in self.orders) / len(self.orders),
        }


# ---------- experiments


def _one_evening(job: tuple[int, Rule, Evening, Place]) -> dict[str, float]:
    seed, rule, evening, place = job
    return City(seed, rule, evening, place).run().report()


def _average(rows: list[dict[str, float]]) -> dict[str, float]:
    return {name: round(statistics.mean(row[name] for row in rows), 3) for name in rows[0]}


def compare(pool: ProcessPoolExecutor, seeds: int, settings_: dict[str, tuple[Evening, Place]], rules: dict[str, Rule]) -> dict:
    jobs = [(s, rule, evening, place) for evening, place in settings_.values() for rule in rules.values() for s in range(seeds)]
    results = iter(list(pool.map(_one_evening, jobs, chunksize=1)))
    return {where: {name: [next(results) for _ in range(seeds)] for name in rules} for where in settings_}


HEAD = f"{'':28}{'extra wait, minutes':>21}{'slowest 5%':>12}{'longest':>9}{'at the edge':>13}{'km per order':>14}{'over 45 min':>13}"


def show(title: str, rows: dict[str, list[dict[str, float]]]) -> dict[str, dict[str, float]]:
    print(f"\n{title}\n{HEAD}")
    table = {name: _average(evenings) for name, evenings in rows.items()}
    for name, m in table.items():
        print(f"  {name:26}{m['extra_wait']:21.1f}{m['extra_wait_p95']:12.1f}{m['extra_wait_longest']:9.1f}"
              f"{m['extra_wait_at_the_edge']:13.1f}{m['km_per_order']:14.2f}{m['over_45_minutes']:13.0%}")  # fmt: skip
    return table


def rules_against_each_other(pool: ProcessPoolExecutor, seeds: int) -> dict:
    found = compare(pool, seeds, {name: (evening, Place()) for name, evening in EVENINGS.items()}, RULES)
    return {name: show(f"{name}: {rows[next(iter(RULES))][0]['orders']:.0f} orders or so, {seeds} evenings each", rows) for name, rows in found.items()}


def cities(pool: ProcessPoolExecutor, seeds: int) -> dict:
    old, new = "before: 10 seconds = 1 km", "now: 5 minutes = 1 km"
    found = compare(pool, seeds, {name: (evening, place) for name, (place, evening) in CITIES.items()}, {name: RULES[name] for name in (old, new)})
    result = {name: show(name, rows) for name, rows in found.items()}
    worst = max(b["extra_wait"] / a["extra_wait"] for rows in found.values() for a, b in zip(rows[old], rows[new], strict=True))
    print(f"\nOn the evening where the new rule helped least, the extra wait was {1 - worst:.0%} shorter than with the old one ({len(CITIES) * seeds} evenings).")
    return {"cities": result, "least_gain_on_any_evening": round(1 - worst, 3)}


def eta_errors(seed: int, evening: Evening) -> list[tuple[float, float]]:
    """For every order that is ready and has no rider yet, every two minutes: how many minutes the ETA was off, when it always
    counted two minutes for the search, and now that it learns from the last deliveries (app/tracking/usual.py)."""
    city, looks = City(seed, Rule(), evening), []

    def look(order: Order) -> None:
        if order.rider is None:
            done = [o for o in city.orders if o.delivered is not None and city.now - o.delivered < RECENT_SECONDS]
            last = sorted(done, key=lambda o: -(o.delivered or 0))[:LAST_DELIVERIES]
            learned = usual(extra_seconds(o.ready, o.delivered - HANDOVER_SECONDS, km(o.pickup, o.drop)) for o in last)
            state = order.state()
            etas = [compute_eta({**state, "usual_extra": extra}, None, city.now) for extra in (None, learned)]
            looks.append((order, city.now, *(eta.seconds for eta in etas if eta)))
            city.at(city.now + 120, look, order)

    for order in city.orders:
        city.at(order.ready + 0.5, look, order)
    city.run()
    # The ETA is about reaching the door, and the lab counts a delivery as done after the handover there.
    return [tuple(abs(now + eta - (o.delivered - HANDOVER_SECONDS)) / 60 for eta in etas) for o, now, *etas in looks]


def honest_etas(pool: ProcessPoolExecutor, seeds: int) -> dict:
    print(f"\n{'ETA of an order without a rider, wrong by (minutes)':54}{'2 minutes for everybody':>25}{'learned':>10}")
    result = {}
    for name, evening in EVENINGS.items():
        errors = [e for part in pool.map(eta_errors, range(seeds), [evening] * seeds) for e in part]
        fixed, learned = (statistics.mean(column) for column in zip(*errors, strict=True))
        result[name] = {"looks": len(errors), "two_minutes": round(fixed, 1), "learned": round(learned, 1)}
        print(f"  {name:52}{fixed:25.1f}{learned:10.1f}")
    return result


def replay(seed: int) -> dict:
    """One rush evening under both rules, small enough for a web page: metres from the middle of town, and seconds."""

    def flat(point: Point) -> tuple[int, int]:
        north, east = km(CENTER, (point[0], CENTER[1])), km(CENTER, (CENTER[0], point[1]))
        return round(math.copysign(east, point[1] - CENTER[1]) * 1000), round(math.copysign(north, point[0] - CENTER[0]) * 1000)

    sides = []
    for name in ("before: 10 seconds = 1 km", "now: 5 minutes = 1 km"):
        city = City(seed, RULES[name], EVENINGS["rush"]).run()
        sides.append({
            "rule": name,
            "report": {key: round(value, 2) for key, value in city.report().items()},
            # when, where, and how many meals were in the bag from there on
            "riders": [[number for when, point, meals in rider.track for number in (round(when), *flat(point), meals)] for rider in city.riders],
            # ready, assigned, picked up, delivered, the kitchen, the customer, and the minutes nobody could have saved
            "orders": [[round(o.ready), round(o.assigned or 0), round(o.picked or 0), round(o.delivered or 0), *flat(o.pickup), *flat(o.drop),
                        round((o.delivered or 0) - o.ready - city.extra_minutes(o) * 60)] for o in city.orders],
        })  # fmt: skip
    averages = json.loads((Path(__file__).resolve().parent.parent / "reports" / "lab-rules.json").read_text(encoding="utf-8"))
    return {"kitchens": [flat(kitchen) for kitchen in city.kitchens], "sides": sides, "averages": averages["rush"]}


def main(argv: Iterable[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seeds", type=int, default=6, help="evenings per rule")
    parser.add_argument("--processes", type=int, default=max(1, (os.cpu_count() or 2) // 3))
    parser.add_argument("--cities", action="store_true")
    parser.add_argument("--eta", action="store_true")
    parser.add_argument("--replay", metavar="FILE")
    parser.add_argument("--json", metavar="FILE", help="write the numbers there as well")
    args = parser.parse_args(argv)
    if args.replay:
        # The one of twelve evenings where the new rule helped as much as it does on average.
        Path(args.replay).write_text(json.dumps(replay(seed=7), separators=(",", ":")), encoding="utf-8")
        return
    started = time.time()
    with ProcessPoolExecutor(args.processes) as pool:
        experiment = cities if args.cities else honest_etas if args.eta else rules_against_each_other
        numbers = experiment(pool, args.seeds)
    print(f"\n{time.time() - started:.0f} s")
    if args.json:
        Path(args.json).write_text(json.dumps(numbers, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
