"""What if two things happen at the same moment? Here every order in which their steps can mix is tried (tests/schedules.py),
and after each one the books must be straight: no order promised to two riders, no rider with more than they can carry.

Every day the short ones are tried in every order there is, and the long ones in all that interrupt somebody once or twice.
EVERY_ORDER=all goes further, which takes half an hour instead of a minute or two, and EVERY_ORDER_REPORT=<file> writes
down how many schedules there were (reports/every-order.json)."""

import json
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path

import pytest

from app.core import keys
from app.core.db import get_engine, session_factory, worker_session_factory
from app.core.errors import AppError
from app.core.redis import get_redis
from app.core.security import Principal
from app.dispatch.engine import dispatch_order
from app.dispatch.worker import expire_offers
from app.orders.service import cancel_undeliverable, cancel_unpaid, change_status, create_order, take_back
from app.payments.service import process_webhook
from app.payments.signature import signature_header
from app.riders.offers import accept_offer, decline_offer
from app.schemas import OrderCreate
from tests.helpers import webhook_body
from tests.schedules import Director, Operation, Run, direct, every_schedule

THOROUGH = os.environ.get("EVERY_ORDER") == "all"
CUSTOMER, KITCHEN, ANNA, BEN, FIRST, SECOND, OFFER, OTHER_OFFER = (uuid.UUID(int=n) for n in range(1, 9))
ADMIN = Principal(uuid.UUID(int=99), "admin")
counted: dict[str, dict] = {}


# ---------- the world, made new for every schedule


CLEAR = "; ".join(f"DELETE FROM {table}" for table in (
    "order_events", "offers", "idempotency_keys", "payment_events", "orders", "riders", "restaurants", "customers", "users"))  # fmt: skip


async def world(
    director: Director, *, room: int = 1, riders: int = 1, orders: int = 1, status: str = "READY", paid: bool = True,
    asked: tuple[tuple[uuid.UUID, uuid.UUID, uuid.UUID], ...] = (), carried: tuple[tuple[uuid.UUID, uuid.UUID], ...] = (),
    second_waits: int = 0,
) -> None:  # fmt: skip
    """Anna stands at the restaurant and Ben a kilometre away, each with room for so many orders. asked: open offers (offer,
    order, rider). carried: accepted orders (order, rider). second_waits: nobody could take the second order for so many
    minutes."""
    people = [(ANNA, 12.970), (BEN, 12.979)][:riders]
    load = {rider: sum(who == rider for _, who in carried) for rider, _ in people}
    has = dict(carried)
    statements = [
        CLEAR,
        f"INSERT INTO users (id, role, name) VALUES ('{CUSTOMER}', 'customer', 'c'), ('{KITCHEN}', 'restaurant', 'k'), "
        + ", ".join(f"('{rider}', 'rider', 'r')" for rider, _ in people),
        f"INSERT INTO customers (id, name, lat, lng) VALUES ('{CUSTOMER}', 'c', 12.99, 77.59)",
        f"INSERT INTO restaurants (id, name, lat, lng, auto_accept) VALUES ('{KITCHEN}', 'k', 12.97, 77.59, true)",
        "INSERT INTO riders (id, name, capacity, active_orders) VALUES " + ", ".join(f"('{r}', 'r', {room}, {load[r]})" for r, _ in people),
    ]
    for number, order in enumerate((FIRST, SECOND)[:orders]):
        rider = f"'{has[order]}'" if order in has else "NULL"
        statements.append(
            "INSERT INTO orders (id, customer_id, restaurant_id, rider_id, status, payment_status, items, total, amount_paid, pickup_lat, "
            "pickup_lng, dropoff_lat, dropoff_lng, prep_minutes, ready_at, dispatch_attempts) VALUES "
            f"('{order}', '{CUSTOMER}', '{KITCHEN}', {rider}, '{status}', '{'PAID' if paid else 'PENDING'}', '[]', 100, {100 if paid else 0}, "
            f"12.97, 77.59, 12.99, 77.59, 15, now() - interval '{number * second_waits * 60 + 5 - number} seconds', {number * min(second_waits, 1)})"
        )
    for offer, order, rider in asked:
        statements.append(f"INSERT INTO offers (id, order_id, rider_id, status, expires_at, distance_km, score, attempt) VALUES "
                          f"('{offer}', '{order}', '{rider}', 'PENDING', now() + interval '30 seconds', 0, 0, 1)")  # fmt: skip
    for order, rider in carried:
        statements.append(f"INSERT INTO offers (id, order_id, rider_id, status, expires_at, distance_km, score, attempt) VALUES "
                          f"('{uuid.uuid4()}', '{order}', '{rider}', 'ACCEPTED', now(), 0, 0, 1)")  # fmt: skip
    await director.watching.execute("; ".join(statements))
    async with get_redis().pipeline(transaction=False) as pipe:
        pipe.flushdb()
        for rider, lat in people:
            pipe.geoadd(keys.RIDERS_GEO, (77.59, lat, str(rider)))
            pipe.zadd(keys.RIDERS_SEEN, {str(rider): time.time()})
        await pipe.execute()


BOOKS = """
    SELECT
      (SELECT count(*) FROM (SELECT 1 FROM offers WHERE status IN ('PENDING', 'ACCEPTED') GROUP BY order_id HAVING count(*) > 1) x)
        AS orders_promised_twice,
      (SELECT count(*) FROM riders r WHERE active_orders + (SELECT count(*) FROM offers f WHERE f.rider_id = r.id AND f.status = 'PENDING')
        > capacity) AS riders_promised_more_than_they_can_carry,
      (SELECT count(*) FROM riders r WHERE active_orders <> (SELECT count(*) FROM orders o WHERE o.rider_id = r.id
        AND o.status IN ('READY', 'PICKED_UP'))) AS riders_with_a_wrong_load,
      (SELECT count(*) FROM offers f JOIN orders o ON o.id = f.order_id WHERE f.status = 'PENDING'
        AND (o.status <> 'READY' OR o.rider_id IS NOT NULL)) AS open_offers_for_nothing,
      (SELECT count(*) FROM orders o WHERE o.status IN ('READY', 'PICKED_UP') AND o.rider_id IS NOT NULL AND NOT EXISTS (
        SELECT 1 FROM offers f WHERE f.order_id = o.id AND f.rider_id = o.rider_id AND f.status = 'ACCEPTED')) AS riders_who_never_accepted
"""


async def in_every_order(
    what: str,
    prepare: Callable[[Director], Awaitable[dict[str, Operation]]],
    check: Callable[[Director, Run], Awaitable[None]],
    every_day: int | None = None,
    thorough: int | None = None,
) -> None:
    """How many interruptions there may be in one schedule; None is every schedule there is."""
    switches, longest = thorough if THOROUGH else every_day, 0
    async with direct(get_engine(), worker_session_factory().kw["bind"]) as director:

        async def look(run: Run) -> None:
            nonlocal longest
            longest = max(longest, len(run.choices))
            crashed = [f"{name}: {result!r}" for name, result in run.results.items() if isinstance(result, BaseException) and not isinstance(result, AppError)]
            assert not crashed, crashed
            books = dict(await director.watching.fetchrow(BOOKS))
            assert not any(books.values()), books
            await check(director, run)

        runs = await every_schedule(director, lambda: prepare(director), look, switches)
    counted[what] = {"schedules": runs, "steps_together": longest, "tried": "every one" if switches is None else f"at most {switches} interruptions"}
    assert runs > 5, what  # otherwise nothing was mixed


@pytest.fixture(scope="module", autouse=True)
def report():
    yield
    if file := os.environ.get("EVERY_ORDER_REPORT"):
        total = sum(row["schedules"] for row in counted.values())
        Path(file).write_text(json.dumps({"schedules": total, "rules_broken": 0, "pairs": counted}, indent=1) + "\n", encoding="utf8")


# ---------- what can happen


def with_session(what: Callable[..., Awaitable[object]], *args: object) -> Operation:
    async def operation() -> object:
        async with session_factory()() as session:
            return await what(session, *args)

    return operation


def accept(rider: uuid.UUID, offer: uuid.UUID = OFFER) -> Operation:
    return with_session(accept_offer, rider, offer)


def decline(rider: uuid.UUID, offer: uuid.UUID = OFFER) -> Operation:
    return with_session(decline_offer, rider, offer)


def move(who: Principal, target: str, order: uuid.UUID = FIRST) -> Operation:
    return with_session(change_status, who, order, target, None)


def dispatch(order: uuid.UUID) -> Operation:
    return lambda: dispatch_order(order)


def time_is_up() -> Operation:
    """The sweeper, at a moment when the 30 seconds of every open offer are over for it."""
    return lambda: expire_offers("TRUE", "timeout")


def worked(run: Run, name: str) -> bool:
    return not isinstance(run.results[name], BaseException)


async def order_now(director: Director, order: uuid.UUID = FIRST) -> dict:
    return dict(await director.watching.fetchrow("SELECT status, rider_id, payment_status, amount_paid FROM orders WHERE id = $1", order))


# ---------- one offer


async def test_a_rider_taps_accept_twice(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, room=2, asked=((OFFER, FIRST, ANNA),))
        return {"one tap": accept(ANNA), "another tap": accept(ANNA)}

    async def check(director: Director, run: Run) -> None:
        assert [worked(run, name) for name in run.results].count(True) == 1
        assert (await order_now(director))["rider_id"] == ANNA

    await in_every_order("a rider taps accept twice", prepare, check, every_day=2)


async def test_a_rider_accepts_in_the_very_moment_their_time_is_up(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, asked=((OFFER, FIRST, ANNA),))
        return {"accept": accept(ANNA), "time is up": time_is_up()}

    async def check(director: Director, run: Run) -> None:
        """The rider got a yes and has the order, or got a no and has nothing."""
        assert ((await order_now(director))["rider_id"] == ANNA) == worked(run, "accept")
        assert worked(run, "accept") or run.results["accept"].code == "OFFER_EXPIRED"

    await in_every_order("an accept, and the end of the 30 seconds", prepare, check)


async def test_a_rider_accepts_while_the_order_is_cancelled(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, asked=((OFFER, FIRST, ANNA),))
        return {"accept": accept(ANNA), "cancel": move(ADMIN, "CANCELLED")}

    async def check(director: Director, run: Run) -> None:
        now = await order_now(director)
        assert worked(run, "cancel") and now["status"] == "CANCELLED" and now["payment_status"] == "REFUND_DUE"
        assert await director.watching.fetchval("SELECT active_orders FROM riders WHERE id = $1", ANNA) == 0

    await in_every_order("an accept, and the order is cancelled", prepare, check)


async def test_a_rider_accepts_on_one_phone_and_declines_on_the_other(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, asked=((OFFER, FIRST, ANNA),))
        return {"accept": accept(ANNA), "decline": decline(ANNA)}

    async def check(director: Director, run: Run) -> None:
        assert worked(run, "accept") != worked(run, "decline")
        assert ((await order_now(director))["rider_id"] == ANNA) == worked(run, "accept")

    await in_every_order("an accept and a decline", prepare, check)


async def test_a_late_accept_and_the_next_rider_who_accepts(client):
    """Anna's time is up, Ben is asked and accepts, and Anna's accept is still on its way."""

    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, riders=2, asked=((OTHER_OFFER, FIRST, BEN),))
        await director.watching.execute(
            "INSERT INTO offers (id, order_id, rider_id, status, expires_at, distance_km, score, attempt, close_reason) "
            f"VALUES ('{OFFER}', '{FIRST}', '{ANNA}', 'EXPIRED', now(), 0, 0, 1, 'timeout')"
        )
        return {"Anna": accept(ANNA), "Ben": accept(BEN, OTHER_OFFER)}

    async def check(director: Director, run: Run) -> None:
        assert not worked(run, "Anna") and run.results["Anna"].code == "OFFER_EXPIRED"
        assert worked(run, "Ben") and (await order_now(director))["rider_id"] == BEN

    await in_every_order("a late accept, and the next rider accepts", prepare, check, every_day=2)


# ---------- the dispatcher


async def test_two_workers_look_for_a_rider_for_the_same_order(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, riders=2)
        return {"one worker": dispatch(FIRST), "another worker": dispatch(FIRST)}

    async def check(director: Director, run: Run) -> None:
        assert await director.watching.fetchval("SELECT count(*) FROM offers WHERE status = 'PENDING'") == 1

    await in_every_order("two workers, one order", prepare, check, every_day=1, thorough=3)


async def test_two_orders_want_the_same_rider_who_has_room_for_one(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, orders=2)
        return {"first order": dispatch(FIRST), "second order": dispatch(SECOND)}

    async def check(director: Director, run: Run) -> None:
        assert await director.watching.fetchval("SELECT count(*) FROM offers WHERE rider_id = $1", ANNA) == 1

    await in_every_order("two orders, one free place", prepare, check, every_day=1, thorough=3)


async def test_an_order_hands_its_rider_over_to_one_that_finds_somebody_itself_at_that_moment(client):
    """The first order sees that the second one has waited longer and needs Anna more. But the second one is being looked at
    too, and may have asked somebody a moment ago."""

    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, riders=2, orders=2, second_waits=10)
        return {"new order": dispatch(FIRST), "order that waited": dispatch(SECOND)}

    async def check(director: Director, run: Run) -> None:
        asked = await director.watching.fetch("SELECT order_id, rider_id FROM offers WHERE status = 'PENDING'")
        assert SECOND in {row["order_id"] for row in asked}  # never forgotten, whoever found somebody for it
        assert len({row["rider_id"] for row in asked}) == len(asked)

    await in_every_order("a rider handed over to an order that is looking itself", prepare, check, every_day=1, thorough=3)


async def test_a_rider_accepts_while_another_order_is_matched_with_them(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, orders=2, asked=((OFFER, FIRST, ANNA),))
        return {"accept": accept(ANNA), "another order": dispatch(SECOND)}

    async def check(director: Director, run: Run) -> None:
        assert worked(run, "accept") and run.results["another order"].outcome == "no_rider"

    await in_every_order("an accept, and another order wants the rider", prepare, check, every_day=1, thorough=3)


async def test_an_order_is_cancelled_while_a_rider_is_found_for_it(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director)
        return {"dispatch": dispatch(FIRST), "cancel": move(ADMIN, "CANCELLED")}

    async def check(director: Director, run: Run) -> None:
        assert (await order_now(director))["status"] == "CANCELLED"

    await in_every_order("a search for a rider, and the order is cancelled", prepare, check, every_day=2)


async def test_an_order_is_given_up_in_the_very_moment_somebody_is_found_for_it(client):
    """It has waited for two hours. Either a rider is being asked now and it goes on, or it is cancelled and nobody is."""

    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director)
        await director.watching.execute("UPDATE orders SET ready_at = now() - interval '3 hours', dispatch_attempts = 9")
        return {"dispatch": dispatch(FIRST), "give up": cancel_undeliverable}

    async def check(director: Director, run: Run) -> None:
        now, asked = await order_now(director), await director.watching.fetchval("SELECT count(*) FROM offers WHERE status = 'PENDING'")
        assert worked(run, "give up") and (run.results["give up"] == 1) == (now["status"] == "CANCELLED")
        assert (now["status"], now["payment_status"], asked) in (("READY", "PAID", 1), ("CANCELLED", "REFUND_DUE", 0))

    await in_every_order("a search for a rider, and the order is given up", prepare, check, every_day=2)


async def test_an_order_is_given_up_while_the_last_rider_still_accepts(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, asked=((OFFER, FIRST, ANNA),))
        await director.watching.execute("UPDATE orders SET ready_at = now() - interval '3 hours', dispatch_attempts = 9")
        return {"accept": accept(ANNA), "time is up": time_is_up(), "give up": cancel_undeliverable}

    async def check(director: Director, run: Run) -> None:
        now = await order_now(director)
        assert (now["rider_id"] == ANNA) == worked(run, "accept")
        assert (now["status"] == "CANCELLED") == (run.results["give up"] == 1)
        assert not (worked(run, "accept") and now["status"] == "CANCELLED")  # somebody who got a yes keeps the order

    await in_every_order("an accept, the end of the 30 seconds, and the order is given up", prepare, check, every_day=1, thorough=3)


async def test_time_is_up_and_the_next_one_is_asked_while_the_first_still_accepts(client):
    """Three at once: the brief's own question, "what happens when a rider accepts after the timeout?"."""

    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, riders=2, asked=((OFFER, FIRST, ANNA),))
        return {"Anna accepts": accept(ANNA), "time is up": time_is_up(), "dispatch": dispatch(FIRST)}

    async def check(director: Director, run: Run) -> None:
        assert ((await order_now(director))["rider_id"] == ANNA) == worked(run, "Anna accepts")

    await in_every_order("an accept, the end of the 30 seconds, and the next search", prepare, check, every_day=1, thorough=2)


# ---------- the order on its way


async def test_ops_take_an_order_back_while_the_rider_collects_it(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, carried=((FIRST, ANNA),))
        return {"take back": with_session(partial(take_back, rider_id=ANNA), ADMIN, FIRST, None), "collect": move(Principal(ANNA, "rider"), "PICKED_UP")}

    async def check(director: Director, run: Run) -> None:
        now = await order_now(director)
        assert worked(run, "take back") != worked(run, "collect")
        assert (now["status"], now["rider_id"]) == (("READY", None) if worked(run, "take back") else ("PICKED_UP", ANNA))

    await in_every_order("taken back, and collected", prepare, check)


async def test_an_order_is_delivered_while_it_is_cancelled(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, status="PICKED_UP", carried=((FIRST, ANNA),))
        return {"deliver": move(Principal(ANNA, "rider"), "DELIVERED"), "cancel": move(ADMIN, "CANCELLED")}

    async def check(director: Director, run: Run) -> None:
        now = await order_now(director)
        assert worked(run, "deliver") != worked(run, "cancel")
        assert now["status"] == ("DELIVERED" if worked(run, "deliver") else "CANCELLED")
        assert now["payment_status"] == ("PAID" if worked(run, "deliver") else "REFUND_DUE")

    await in_every_order("delivered, and cancelled", prepare, check)


# ---------- money


def payment(event_id: str, second: int = 0) -> Operation:
    raw = webhook_body(str(FIRST), 100, event_id)
    return with_session(process_webhook, raw, signature_header("whsec_aiopen_r2_test", raw, int(time.time()) - second))


async def test_the_payment_arrives_twice_at_once(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, status="PLACED", paid=False)
        return {"the event": payment("evt_1", 1), "the same event, signed again": payment("evt_1", 2)}

    async def check(director: Director, run: Run) -> None:
        now = await order_now(director)
        assert sorted(result["duplicate"] for result in run.results.values()) == [False, True]
        assert (now["status"], now["amount_paid"]) == ("ACCEPTED", 100)

    await in_every_order("one payment, delivered twice", prepare, check)


@pytest.mark.parametrize("who", ["the customer", "the clock"])
async def test_an_order_is_cancelled_while_the_payment_arrives(client, who):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, status="PLACED", paid=False)
        await director.watching.execute("UPDATE orders SET updated_at = now() - interval '2 hours'")
        cancel = move(Principal(CUSTOMER, "customer"), "CANCELLED") if who == "the customer" else cancel_unpaid
        return {"payment": payment("evt_1"), "cancel": cancel}

    async def check(director: Director, run: Run) -> None:
        """Whoever comes first, the customer has their food coming or their money back, and what they were told is true."""
        now = await order_now(director)
        assert worked(run, "payment") and now["amount_paid"] == 100
        cancelled = worked(run, "cancel") and run.results["cancel"] != 0  # the clock says how many orders it has cancelled
        assert (now["status"], now["payment_status"]) == (("CANCELLED", "REFUND_DUE") if cancelled else ("ACCEPTED", "PAID"))

    await in_every_order(f"a payment, and {who} cancels", prepare, check)


async def test_the_customers_phone_sends_the_order_twice_at_once(client):
    async def prepare(director: Director) -> dict[str, Operation]:
        await world(director, orders=0)
        body = OrderCreate(restaurant_id=KITCHEN, items=[{"name": "Dosa", "price": 60}])
        return {name: with_session(create_order, Principal(CUSTOMER, "customer"), body, "one key") for name in ("once", "twice")}

    async def check(director: Director, run: Run) -> None:
        assert await director.watching.fetchval("SELECT count(*) FROM orders") == 1
        answers = [result for result in run.results.values() if not isinstance(result, BaseException)]
        assert len({order.id for order, _, _ in answers}) == 1 and sum(not again for _, _, again in answers) == 1

    await in_every_order("one order, sent twice", prepare, check, every_day=1)
