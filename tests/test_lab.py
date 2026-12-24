"""The test city (scripts/lab.py) is only worth something if it decides like the real engine. So both get the same questions."""

import itertools
import random
import time
import uuid
from datetime import UTC, datetime

import pytest

from app.core import keys
from app.core.db import session_factory
from app.core.geo import random_point_near
from app.core.redis import get_redis
from app.dispatch import scoring
from app.dispatch.engine import dispatch_order, reach_km
from app.models import Customer, Offer, Order, Restaurant, Rider, User
from scripts import lab

HERE = lab.CENTER


async def in_the_database(city: lab.City, fleet: str) -> dict[int, uuid.UUID]:
    """The same moment for the real engine: riders with what they carry and are being asked about, and the orders that wait."""
    ids = {i: uuid.uuid4() for i in range(-2, 1000)}
    kitchen, customer = ids[-1], ids[-2]
    moment = lambda seconds: datetime.fromtimestamp(seconds, UTC)  # noqa: E731
    async with session_factory()() as s, s.begin():
        s.add_all([User(id=kitchen, role="restaurant", name="Kitchen"), User(id=customer, role="customer", name="Customer"),
                   *(User(id=ids[r.id], role="rider", name="Rider") for r in city.riders)])  # fmt: skip
        await s.flush()
        s.add_all([Restaurant(id=kitchen, name="Kitchen", lat=HERE[0], lng=HERE[1], fleet=fleet), Customer(id=customer, name="Customer"),
                   *(Rider(id=ids[r.id], name="Rider", capacity=r.bags, active_orders=len(r.orders), fleet=fleet) for r in city.riders)])  # fmt: skip
        await s.flush()
        for order in city.orders:
            s.add(Order(id=ids[order.id], customer_id=customer, restaurant_id=kitchen, rider_id=ids[order.rider.id] if order.rider else None,
                        status=order.status, payment_status="PAID", total=100, amount_paid=100, fleet=fleet,
                        pickup_lat=order.pickup[0], pickup_lng=order.pickup[1], dropoff_lat=order.drop[0], dropoff_lng=order.drop[1],
                        ready_at=moment(order.ready), assigned_at=moment(order.assigned) if order.assigned else None,
                        dispatch_attempts=order.attempts, reach_km=order.reach))  # fmt: skip
        await s.flush()
        for rider in city.riders:
            s.add_all(Offer(order_id=ids[order.id], rider_id=ids[rider.id], expires_at=moment(city.now + 25)) for order in rider.asked)
        for order in city.orders:
            s.add_all(Offer(order_id=ids[order.id], rider_id=ids[rider], status="EXPIRED", close_reason="timeout",
                            created_at=moment(asked), expires_at=moment(asked + 30)) for rider, asked in order.let_go.items())  # fmt: skip
    redis = get_redis()
    for rider in city.riders:
        await redis.geoadd(keys.RIDERS_GEO, (rider.at[1], rider.at[0], str(ids[rider.id])))
        await redis.zadd(keys.RIDERS_SEEN, {str(ids[rider.id]): city.now})
    return ids


def some_moment(rng: random.Random) -> tuple[lab.City, lab.Order]:
    """Anything from a quiet afternoon with ten free riders to a rush with one."""
    city = lab.City(0, lab.Rule(), (), lab.Place(riders=0))
    city.now = time.time()
    numbers = itertools.count(100)

    def order(waited: float, attempts: int = 1) -> lab.Order:
        pickup = random_point_near(*HERE, 5.0, rng)
        made = lab.Order(next(numbers), pickup, random_point_near(*pickup, 4.0, rng), city.now - waited, attempts=attempts)
        made.reach = reach_km(rng.choice(["normal", "surge"])) if attempts else None
        city.orders.append(made)
        return made

    for number in range(rng.choice([1, 1, 2, 5, 12])):
        rider = lab.Rider(number, random_point_near(*HERE, 7.0, rng), bags=2)
        for _ in range(rng.choice([0, 1, 1, 2, 2])):
            carried = order(rng.uniform(60, 1500))
            if rng.random() < 0.3:
                rider.asked.append(carried)
            else:
                carried.rider, carried.assigned, carried.status = rider, city.now - rng.uniform(0, 1000), rng.choice(["READY", "PICKED_UP"])
                rider.orders.append(carried)
        city.riders.append(rider)
    for _ in range(rng.choice([0, 1, 4, 12])):
        waiting = order(rng.uniform(0, 2400))
        city.waiting[waiting.id] = waiting
    new = order(0.0, attempts=0)
    city.waiting[new.id] = new
    for rider, waiting in itertools.product(city.riders, city.waiting.values()):
        if rng.random() < 0.2:  # was asked about it, and let it go: half a minute ago, or long enough ago to be asked again
            waiting.let_go[rider.id] = city.now - rng.choice([31, 90])
    return city, new


async def test_the_engine_and_the_lab_give_the_same_answers(client):
    rng, seen = random.Random(23), {"nobody": 0, "this order": 0, "a needier one": 0}
    for i in range(60):
        city, new = some_moment(rng)
        ids = await in_the_database(city, fleet=f"moment-{i}")
        result = await dispatch_order(ids[new.id])
        city.now = time.time()
        expected = city.decide(new)
        if expected is None:
            assert result.outcome == "no_rider", i
            seen["nobody"] += 1
        else:
            order, rider = expected
            assert (result.order_id, result.rider_id) == (ids[order.id], ids[rider.id]), i
            seen["this order" if order is new else "a needier one"] += 1
        await get_redis().delete(keys.RIDERS_GEO, keys.RIDERS_SEEN)
    assert min(seen.values()) >= 5, seen  # each kind of answer came up


def test_matching_everybody_finds_the_cheapest_pairs():
    rng = random.Random(5)
    for _ in range(200):
        rows, columns = rng.randint(1, 5), rng.randint(1, 5)
        cost = [[rng.uniform(-5, 9) for _ in range(columns)] for _ in range(rows)]
        pairs, size = lab.cheapest_pairs(cost), min(rows, columns)
        assert len({row for row, _ in pairs}) == len({column for _, column in pairs}) == len(pairs) == size
        every = (zip(r, c, strict=True) for r in itertools.permutations(range(rows), size) for c in itertools.combinations(range(columns), size))
        assert sum(cost[r][c] for r, c in pairs) == pytest.approx(min(sum(cost[r][c] for r, c in some) for some in every))


def test_an_evening_can_be_repeated_and_everybody_gets_their_food():
    place = lab.Place(riders=12, kitchens=8)
    first, again = (lab.City(7, lab.Rule(), lab.EVENINGS["rush"], place).run() for _ in range(2))
    assert first.report() == again.report()
    for order in first.orders:
        assert order.ready <= order.assigned < order.picked < order.delivered
    assert all(not rider.orders and not rider.asked for rider in first.riders)
    assert lab.Rule().seconds_per_km == scoring.WAITING_SECONDS_PER_KM  # production's number is back where it was


def test_the_old_rule_made_everybody_wait_longer_in_a_rush():
    place = lab.Place(riders=20, kitchens=15)
    before, now = (
        [lab.City(seed, lab.RULES[rule], lab.EVENINGS["rush"], place).run().report() for seed in range(2)]
        for rule in ("before: 10 seconds = 1 km", "now: 5 minutes = 1 km")
    )
    for old, new in zip(before, now, strict=True):
        for what in ("extra_wait", "extra_wait_p95", "extra_wait_at_the_edge", "km_per_order"):
            assert new[what] < old[what] * 0.95, what
