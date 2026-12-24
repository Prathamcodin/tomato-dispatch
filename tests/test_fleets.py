"""Test runs are worlds of their own (app/dispatch/fleets.py): what one leaves behind never disturbs the next."""

import itertools
import uuid

import pytest
from sqlalchemy import select

from app.core.db import session_factory
from app.dispatch.engine import dispatch_order, work_for
from app.dispatch.fleets import fits, new_fleet
from app.models import Restaurant, Rider, User
from tests.helpers import NEAR, actors, give, open_offers, ping, ready_order, sql

EARLIER, WORLD, SAME_TIME, LATER, HELPERS, LATE_HELPERS = (
    "1766512340000-aaaaaaaa", "1766512345000-3fa9c1d2", "1766512345000-ffffffff", "1766512349000-00000000", "1766512347000+", "1766512350000+",
)  # fmt: skip
EVERYBODY = [None, EARLIER, WORLD, SAME_TIME, LATER, HELPERS, LATE_HELPERS]
TOGETHER = {
    None: {None, HELPERS, LATE_HELPERS},  # the real city
    EARLIER: {EARLIER, HELPERS, LATE_HELPERS},
    WORLD: {WORLD, HELPERS, LATE_HELPERS},
    SAME_TIME: {SAME_TIME, HELPERS, LATE_HELPERS},
    LATER: {LATER, LATE_HELPERS},  # the helpers were there before it, and are somebody else's
    HELPERS: {None, EARLIER, WORLD, SAME_TIME, HELPERS, LATE_HELPERS},
    LATE_HELPERS: set(EVERYBODY),
}


async def test_who_works_with_whom(client):
    names = {uuid.uuid4(): fleet for fleet in EVERYBODY}
    async with session_factory()() as s, s.begin():
        s.add_all([User(id=i, role=role, name="Somebody") for i in names for role in ["rider"]])
        await s.flush()
        s.add_all([Rider(id=i, name="Rider", fleet=fleet) for i, fleet in names.items()])
    async with session_factory()() as s:
        found = {fleet: {names[i] for i in await s.scalars(select(Rider.id).where(fits(Rider.fleet, fleet)))} for fleet in EVERYBODY}
    assert found == TOGETHER
    for one, other in itertools.product(EVERYBODY, repeat=2):  # riders for an order, orders for a rider: the same answer
        assert (one in found[other]) == (other in found[one]), (one, other)


@pytest.mark.parametrize(
    ("made", "kind"), [({"riders": 1, "restaurants": 1}, "-"), ({"riders": 3}, "+"), ({"restaurants": 1, "customers": 2}, "+"), ({"customers": 1}, None)]
)
async def test_what_the_test_hook_makes(client, made, kind):
    await client.post("/api/eval/actors", json={**made, "near": NEAR})
    async with session_factory()() as s:
        fleets = {*await s.scalars(select(Rider.fleet)), *await s.scalars(select(Restaurant.fleet))}
    assert len(fleets) == (kind is not None)
    for name in fleets:
        assert name[13] == kind and name[:13].isdigit() and len(name) <= 32


def test_names_are_in_the_order_in_which_they_were_made():
    names = [new_fleet(riders=1, restaurants=i % 2) for i in range(50)]
    assert [n[:13] for n in names] == sorted(n[:13] for n in names)


async def test_a_restaurant_made_without_riders_leaves_nothing_behind_for_the_next_test(client):
    """As a check of the order states would do it: no riders, so its order stays READY. Then somebody checks the dispatch."""
    states = await actors(client)
    left_over = await ready_order(client, states["customers"][0], states["restaurants"][0])
    assert (await dispatch_order(uuid.UUID(left_over["id"]))).outcome == "no_rider"
    await sql("UPDATE orders SET ready_at = now() - interval '1 hour'")  # by now it needs a rider more than anybody

    dispatch = await actors(client, riders=1)
    (rider,), (rest,), (cust,) = dispatch["riders"], dispatch["restaurants"], dispatch["customers"]
    await ping(client, rider, rest["lat"], rest["lng"])
    assert (await work_for(uuid.UUID(rider["id"])))[1] == []
    order = await ready_order(client, cust, rest)
    await give(client, order, rider)
    assert (await dispatch_order(uuid.UUID(left_over["id"]))).outcome == "no_rider" and not await open_offers(client, rider)

    # A rider made on their own afterwards can only be meant for somebody who is there already.
    helper = (await actors(client, riders=1, restaurants=0, customers=0))["riders"][0]
    await ping(client, helper, rest["lat"], rest["lng"])
    await give(client, left_over, helper)


async def test_a_person_trying_things_out_does_not_disturb_a_test_run(client):
    a = await actors(client)
    waiting = await ready_order(client, a["customers"][0], a["restaurants"][0])
    await sql("UPDATE orders SET fleet = NULL")  # as if they had all signed up
    world = await actors(client, riders=1)
    (rider,), (rest,) = world["riders"], world["restaurants"]
    await ping(client, rider, rest["lat"], rest["lng"])
    assert (await dispatch_order(uuid.UUID(waiting["id"]))).outcome == "no_rider"
    person = (await actors(client, riders=1, restaurants=0, customers=0))["riders"][0]
    await sql("UPDATE riders SET fleet = NULL WHERE id = :id", id=uuid.UUID(person["id"]))
    await ping(client, person, rest["lat"], rest["lng"])
    order = await ready_order(client, world["customers"][0], rest)
    await give(client, order, rider)
    await give(client, waiting, person)
