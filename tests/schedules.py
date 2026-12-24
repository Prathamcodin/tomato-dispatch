"""Two things happen at the same moment. In which order do their steps mix? In any. So this tries them all, one after the
other, with the real code and the real Postgres.

A step is one statement, or the commit. Every operation stops before each of its steps and waits until it is told to go
on. One run follows one schedule: "first the accept, then the sweeper, then the accept again ...". Wherever somebody else
could have been next, there is another schedule to try, until none is left. (This is how model checkers work, only that
nothing is a model here.)

Postgres takes part in it: whoever needs a lock that one of the others holds is stuck, and then it is up to the others to go
on. If everybody is stuck, that is a deadlock, and a failure. Somebody from outside may hold a lock for a moment too: when
Postgres cleans a table up, for example. That is not our business, and it is over soon, so then we only wait.

With `switches`, only schedules that interrupt somebody at most so many times are tried. For long operations there are too
many others, and nearly every such bug needs no more than two interruptions.

What this cannot see is what two statements do to each other while both are running: a statement is one step here. The
tests that let many workers loose at the same time are for that."""

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field

import asyncpg
from sqlalchemy import event
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.util import await_only

from app.core.config import settings

Operation = Callable[[], Awaitable[object]]

# How many of these backends ($1) wait for one of us ($2)? Also through somebody outside, who stands in line before them and
# waits for one of us. Whoever waits for outsiders alone does not count.
HELD_UP_BY_US = """
    WITH RECURSIVE waits (backend, for_whom) AS (
        SELECT backend, unnest(pg_blocking_pids(backend)) FROM unnest($1::int[]) AS backend
        UNION SELECT backend, unnest(pg_blocking_pids(for_whom)) FROM waits WHERE for_whom <> ALL ($2::int[])
    )
    SELECT count(DISTINCT backend) FROM waits WHERE for_whom = ANY ($2::int[])
"""


@dataclass
class Stop:
    """Somebody is about to do this, and waits for the signal."""

    what: str
    backend: int  # the process in Postgres that serves them
    signal: asyncio.Future


@dataclass
class Choice:
    could_go: list[str]
    went: str
    step: str
    interrupted: bool  # whoever went before could have gone on


@dataclass
class Run:
    choices: list[Choice]
    results: dict[str, object]  # what each operation returned, or the exception it raised

    def __str__(self) -> str:
        return "\n".join(f"  {n + 1:2}. {choice.went}: {choice.step}" for n, choice in enumerate(self.choices))


@dataclass
class Director:
    """Lets the operations take their steps in the order somebody else has thought of."""

    watching: asyncpg.Connection
    names: dict[asyncio.Task, str] = field(default_factory=dict)
    stopped: dict[str, Stop] = field(default_factory=dict)
    backends: dict[str, int] = field(default_factory=dict)
    news: asyncio.Event = field(default_factory=asyncio.Event)

    def before_a_step(self, connection: Connection, what: str) -> None:
        """Called by SQLAlchemy before each statement and each commit."""
        name = self.names.get(asyncio.current_task())  # type: ignore[arg-type]
        if name is not None:
            backend = connection.connection.driver_connection.get_server_pid()
            await_only(self._wait_for_the_signal(name, " ".join(what.split())[:110], backend))

    async def _wait_for_the_signal(self, name: str, what: str, backend: int) -> None:
        signal = asyncio.get_running_loop().create_future()
        # Whoever had this connection before has given it back, and is not the one who waits on it now
        self.backends = {who: theirs for who, theirs in self.backends.items() if theirs != backend} | {name: backend}
        self.stopped[name] = Stop(what, backend, signal)
        self.news.set()
        await signal

    async def _until_all_stand_still(self, tasks: dict[str, asyncio.Task]) -> None:
        """Everybody has finished, stands before a step, or waits in Postgres for a lock that one of the others holds."""
        while True:
            moving = [name for name, task in tasks.items() if not task.done() and name not in self.stopped]
            if not moving:
                return
            self.news.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.news.wait(), 0.002)
                continue
            # Really held up by one of us, and not just about to notice that the lock is free: only then is this the moment
            # that a repetition of the same schedule will come to as well.
            theirs, ours = [self.backends.get(name, 0) for name in moving], list(self.backends.values())
            if await self.watching.fetchval(HELD_UP_BY_US, theirs, ours) == len(moving):
                return

    async def run(self, operations: dict[str, Operation], schedule: list[str]) -> Run:
        """Follow the schedule as far as it goes; then everybody finishes what they have begun, one after the other."""
        self.names, self.stopped, self.backends = {}, {}, {}
        tasks = {name: asyncio.create_task(operation()) for name, operation in operations.items()}  # type: ignore[arg-type]
        for name, task in tasks.items():
            self.names[task] = name
            task.add_done_callback(lambda _: self.news.set())
        choices: list[Choice] = []
        try:
            while True:
                await self._until_all_stand_still(tasks)
                could_go = [name for name in operations if name in self.stopped]
                if not could_go:
                    stuck = [name for name, task in tasks.items() if not task.done()]
                    assert not stuck, f"{' and '.join(stuck)} wait for each other for ever:\n{Run(choices, {})}"
                    break
                last = choices[-1].went if choices else None
                went = schedule[len(choices)] if len(choices) < len(schedule) else last if last in could_go else could_go[0]
                assert went in could_go, f"{went} could go on here the last time, and now only {could_go} can:\n{Run(choices, {})}"
                stop = self.stopped.pop(went)
                choices.append(Choice(could_go, went, stop.what, interrupted=last in could_go and went != last))
                stop.signal.set_result(None)
        finally:
            for task in tasks.values():
                task.cancel()
            results = await asyncio.gather(*tasks.values(), return_exceptions=True)
        return Run(choices, dict(zip(tasks, results, strict=True)))


@contextlib.asynccontextmanager
async def direct(*engines: AsyncEngine) -> AsyncIterator[Director]:
    watching = await asyncpg.connect(settings.database_url.replace("+asyncpg", ""))
    director = Director(watching)

    def statement(connection, _cursor, sql, *_) -> None:
        director.before_a_step(connection, sql)

    def commit(connection) -> None:
        director.before_a_step(connection, "COMMIT")

    for engine in engines:
        event.listen(engine.sync_engine, "before_cursor_execute", statement)
        event.listen(engine.sync_engine, "commit", commit)
    try:
        yield director
    finally:
        for engine in engines:
            event.remove(engine.sync_engine, "before_cursor_execute", statement)
            event.remove(engine.sync_engine, "commit", commit)
        await watching.close()


async def every_schedule(
    director: Director, prepare: Callable[[], Awaitable[dict[str, Operation]]], check: Callable[[Run], Awaitable[None]],
    switches: int | None = None,
) -> int:  # fmt: skip
    """Run the operations in every order there is. Each time `prepare` makes the world new, and `check` looks at it after."""
    to_try, runs = [[]], 0
    while to_try:
        schedule = to_try.pop()
        run = await director.run(await prepare(), schedule)
        runs += 1
        try:
            await check(run)
        except AssertionError as problem:
            raise AssertionError(f"{problem}\nwith this schedule:\n{run}\n  results: {run.results}") from problem
        so_far = 0
        for i, choice in enumerate(run.choices):
            if i >= len(schedule):
                last = run.choices[i - 1].went if i else None
                for other in choice.could_go:
                    if other != choice.went and (switches is None or so_far + (last in choice.could_go and other != last) <= switches):
                        to_try.append([c.went for c in run.choices[:i]] + [other])
            so_far += choice.interrupted
    return runs
