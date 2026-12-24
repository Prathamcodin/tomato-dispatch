"""Can the director of tests/schedules.py be trusted? It has to notice a deadlock, and must not take a short wait for one.

It could. Whoever waited for any lock at all counted as stuck, also if nobody of ours held it, but Postgres itself for a moment, to
clean a table up. Then a test failed for no good reason, and said that two operations wait for each other for ever."""

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator

import asyncpg
import pytest
from sqlalchemy import text

from app.core.config import settings
from app.core.db import get_engine, session_factory, worker_session_factory
from tests.schedules import Director, Operation, direct, every_schedule
from tests.test_every_order import ANNA, BEN, FIRST, OFFER, accept, time_is_up, world


@contextlib.asynccontextmanager
async def an_outsider() -> AsyncIterator[asyncpg.Connection]:
    connection = await asyncpg.connect(settings.database_url.replace("+asyncpg", ""))
    try:
        yield connection
    finally:
        await connection.close()


def one_after_the_other(*riders: uuid.UUID) -> Operation:
    """One transaction that changes these riders in this order, and so locks them in this order."""

    async def operation() -> None:
        async with session_factory()() as session, session.begin():
            for rider in riders:
                await session.execute(text("UPDATE riders SET name = 'x' WHERE id = :id"), {"id": rider})

    return operation


async def test_a_deadlock_is_noticed(client):
    async def prepare() -> dict[str, Operation]:
        await world(director, riders=2)
        return {"one": one_after_the_other(ANNA, BEN), "another": one_after_the_other(BEN, ANNA)}

    async def nothing_to_check(_) -> None: ...

    async with direct(get_engine()) as director:
        with pytest.raises(AssertionError, match="one and another wait for each other for ever"):
            await every_schedule(director, prepare, nothing_to_check)


async def test_a_lock_that_somebody_outside_holds_for_a_moment_is_no_deadlock(client):
    """As Postgres does it when it gives the empty end of a table back: the whole table is locked, and it never waits in line for that."""
    locked = 0

    async def clean_up_all_the_time(connection: asyncpg.Connection) -> None:
        nonlocal locked
        while True:
            with contextlib.suppress(asyncpg.LockNotAvailableError):
                async with connection.transaction():
                    await connection.execute("LOCK TABLE riders IN ACCESS EXCLUSIVE MODE NOWAIT")
                    locked += 1
                    await asyncio.sleep(0.02)
            await asyncio.sleep(0.02)

    async def how_many_schedules() -> int:
        async def prepare() -> dict[str, Operation]:
            await world(director, asked=((OFFER, FIRST, ANNA),))
            return {"accept": accept(ANNA), "time is up": time_is_up()}

        async def check(run) -> None:
            assert await director.watching.fetchval("SELECT count(*) FROM offers WHERE status = 'PENDING'") == 0

        async with direct(get_engine(), worker_session_factory().kw["bind"]) as director:
            return await every_schedule(director, prepare, check)

    undisturbed = await how_many_schedules()
    async with an_outsider() as connection:
        cleaning = asyncio.create_task(clean_up_all_the_time(connection))
        try:
            assert await how_many_schedules() == undisturbed > 5
        finally:
            cleaning.cancel()
            await asyncio.gather(cleaning, return_exceptions=True)
    assert locked > 5


async def test_waiting_behind_an_outsider_who_waits_for_one_of_us(client):
    """One of us has changed a rider and not committed yet, an outsider wants the whole table and waits for that, and the other
    one of us has to wait behind the outsider. Nothing goes on until the first of us does: waiting for the outsider would be for ever."""
    async with an_outsider() as connection, an_outsider() as watching, direct(get_engine()) as director:
        await world(director, riders=2)
        waits = f"SELECT cardinality(pg_blocking_pids({connection.get_server_pid()})) > 0"

        async def take_the_table() -> None:
            async with connection.transaction():
                await connection.execute("LOCK TABLE riders IN ACCESS EXCLUSIVE MODE")

        async def one() -> None:
            async with session_factory()() as session, session.begin():
                await session.execute(text("UPDATE riders SET name = 'x' WHERE id = :id"), {"id": ANNA})
                outsiders.append(asyncio.create_task(take_the_table()))
                while not await watching.fetchval(waits):  # noqa: ASYNC110 - Postgres does not say when somebody starts to wait
                    await asyncio.sleep(0.01)

        outsiders: list[asyncio.Task] = []
        run = await asyncio.wait_for(director.run({"one": one, "another": one_after_the_other(BEN)}, ["one", "another"]), timeout=20)
        await asyncio.wait_for(asyncio.gather(*outsiders), timeout=5)
    assert run.results == {"one": None, "another": None}, run
    assert [choice.went for choice in run.choices] == ["one", "another", "one", "another"], run


async def test_who_gave_a_connection_back_does_not_wait_on_it(client):
    """The next one to use it may be stuck. That says nothing about who had it before."""
    async with direct(get_engine()) as director:
        for name in ("one", "another"):
            stop = asyncio.create_task(director._wait_for_the_signal(name, "a step", backend=4711))
            await asyncio.sleep(0)
            assert director.backends == {name: 4711} and isinstance(director, Director)
            stop.cancel()
