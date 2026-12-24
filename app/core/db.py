"""Database connections: two fixed pools, one for the API and one for the dispatch worker, and one connection for health checks.

Two, so that a crowd of polling riders can never take the connections that matching riders and orders needs.

Health checks do not stand in line with everybody else: in a rush that takes seconds, and a busy server must not look
broken. A load balancer would take it out, and all its customers would go to the next one.

Fixed, because a pool that opens extra connections when it is busy (SQLAlchemy's "overflow") throws them away right
after, and opening a connection costs Postgres far more than the query does. Under load that feeds on itself: the
busier we get, the more work we make. With a fixed pool a request waits a few milliseconds for its turn instead, and
whoever asked first gets the next connection.

A connection that sat idle may have died unnoticed, so it is tried before use. One that was used moments ago is not:
SQLAlchemy's usual pre-ping would add three round trips to every single request.
"""

import asyncio
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable

from asyncpg import InterfaceError, InternalClientError, PostgresError
from sqlalchemy import CollectionAggregate, Text, any_, cast, event, literal, select, text
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.exc import DisconnectionError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool
from sqlalchemy.util import memoized_property
from sqlalchemy.util.queue import AsyncAdaptedQueue

from app.core.config import settings

TRY_AFTER_IDLE_SECONDS = 20

_engine: AsyncEngine | None = None
_worker_engine: AsyncEngine | None = None
_health_engine: AsyncEngine | None = None
_sessions: async_sessionmaker[AsyncSession] | None = None
_read_sessions: async_sessionmaker[AsyncSession] | None = None
_worker_sessions: async_sessionmaker[AsyncSession] | None = None
_worker_read_sessions: async_sessionmaker[AsyncSession] | None = None


class FirstComeFirstServed(asyncio.LifoQueue):
    """The free connections, and the line of those who wait for one.

    asyncio's own queue wakes up whoever waits longest when a connection comes back, but anybody who asks in that moment
    may take it, and the one who waited goes to the back of the line. With 120 callers for 10 connections the unluckiest
    waited 1.4 s that way, and 0.3 s now that the connection is handed to the next one directly."""

    def __init__(self, maxsize: int = 0) -> None:
        super().__init__(maxsize)
        self._line: OrderedDict[asyncio.Future, None] = OrderedDict()  # and not a deque: people leave from the middle too

    def put_nowait(self, item: object) -> None:
        while self._line:
            turn, _ = self._line.popitem(last=False)
            if not turn.done():  # it is when somebody is just giving up
                turn.set_result(item)
                return
        super().put_nowait(item)

    async def get(self) -> object:
        if not self.empty():  # then nobody waits
            return self.get_nowait()
        turn = asyncio.get_running_loop().create_future()
        self._line[turn] = None
        try:
            return await turn
        except asyncio.CancelledError:
            if turn.done() and not turn.cancelled():  # we got it in the very moment we gave up: it is for the next one
                self.put_nowait(turn.result())
            raise
        finally:
            self._line.pop(turn, None)


class _FairQueue(AsyncAdaptedQueue):
    @memoized_property
    def _queue(self) -> asyncio.Queue:
        return FirstComeFirstServed(self.maxsize)


class FairPool(AsyncAdaptedQueuePool):
    _queue_class = _FairQueue


def _create_engine(size: int, name: str, url: str | None) -> AsyncEngine:
    engine = create_async_engine(
        url or settings.database_url,
        poolclass=FairPool,
        pool_size=size,
        max_overflow=0,
        pool_timeout=settings.db_pool_timeout_seconds,
        pool_use_lifo=True,  # the connection used last has its statements prepared already
        connect_args={"timeout": 5, "command_timeout": 20, "server_settings": {"application_name": name}},
    )

    @event.listens_for(engine.sync_engine, "checkin")
    def remember(_connection, record) -> None:
        record.info["used_at"] = time.monotonic()

    @event.listens_for(engine.sync_engine, "checkout")
    def still_there(connection, record, _proxy) -> None:
        """Raising DisconnectionError makes the pool open a new connection in this one's place."""
        if connection.driver_connection.is_closed():  # the server closed it, for example by restarting
            raise DisconnectionError("closed by the server")
        if time.monotonic() - record.info.get("used_at", time.monotonic()) > TRY_AFTER_IDLE_SECONDS:
            try:
                connection.run_async(lambda driver: driver.execute("SELECT 1", timeout=3))
            except Exception as exc:
                raise DisconnectionError("died while idle") from exc

    return engine


def init_db(url: str | None = None) -> None:
    global _engine, _worker_engine, _health_engine, _sessions, _read_sessions, _worker_sessions, _worker_read_sessions
    _engine = _create_engine(settings.db_pool_size, "tomato-api", url)  # each of them connects when first used
    _worker_engine = _create_engine(settings.db_worker_pool_size, "tomato-worker", url)
    _health_engine = _create_engine(1, "tomato-health", url)
    _sessions = async_sessionmaker(_engine, expire_on_commit=False)
    # Reading needs no transaction around it: that saves two round trips each time.
    _read_sessions = async_sessionmaker(_engine.execution_options(isolation_level="AUTOCOMMIT"), expire_on_commit=False)
    _worker_sessions = async_sessionmaker(_worker_engine, expire_on_commit=False)
    _worker_read_sessions = async_sessionmaker(_worker_engine.execution_options(isolation_level="AUTOCOMMIT"), expire_on_commit=False)


def get_engine() -> AsyncEngine:
    if _engine is None:
        init_db()
    assert _engine is not None
    return _engine


def session_factory() -> async_sessionmaker[AsyncSession]:
    if _sessions is None:
        init_db()
    assert _sessions is not None
    return _sessions


def read_session_factory() -> async_sessionmaker[AsyncSession]:
    if _read_sessions is None:
        init_db()
    assert _read_sessions is not None
    return _read_sessions


def worker_read_session_factory() -> async_sessionmaker[AsyncSession]:
    """The worker's connections, for a look without a transaction around it."""
    if _worker_read_sessions is None:
        init_db()
    assert _worker_read_sessions is not None
    return _worker_read_sessions


def worker_session_factory() -> async_sessionmaker[AsyncSession]:
    """For everything the dispatch worker does, wherever it runs."""
    if _worker_sessions is None:
        init_db()
    assert _worker_sessions is not None
    return _worker_sessions


async def close_db() -> None:
    global _engine, _worker_engine, _health_engine, _sessions, _read_sessions, _worker_sessions, _worker_read_sessions
    for engine in (_engine, _worker_engine, _health_engine):
        if engine is not None:
            await engine.dispose()
    _engine = _worker_engine = _health_engine = _sessions = _read_sessions = _worker_sessions = _worker_read_sessions = None


async def ping() -> None:
    """Does Postgres answer? Raises if it does not."""
    if _health_engine is None:
        init_db()
    assert _health_engine is not None
    async with _health_engine.connect() as connection:
        await connection.execute(text("SELECT 1"))


async def get_session() -> AsyncIterator[AsyncSession]:
    """For requests that change something."""
    async with session_factory()() as session:
        yield session


async def get_read_session() -> AsyncIterator[AsyncSession]:
    """For requests that only look."""
    async with read_session_factory()() as session:
        yield session


def any_of(ids: Iterable[uuid.UUID | str]) -> CollectionAggregate:
    """For `column == any_of(ids)`: many ids in one parameter, so that it is the same statement for 3 riders and for 30,000
    (with a parameter for each, 32,767 are the most there can be).

    They travel as text. The first time a connection sends a uuid[], the driver stops to ask Postgres what that is. That
    took 25 ms, and 115 for each of twelve new connections at once, as after a restart in a rush. With text it is 4 and 15.

    The SELECT turns the texts into ids once, and not again for every row. It stays a list to look in, not a table to join:
    Postgres keeps its plans, and one made while there were no riders yet compared all with all when there were 3,000."""
    uuids = ARRAY(UUID(as_uuid=True))
    once = select(cast(literal([str(i) for i in ids], ARRAY(Text)), uuids)).scalar_subquery()
    return any_(cast(once, uuids))  # without this cast it would mean "any row of the SELECT"


async def fetch(statement: str, *args: object) -> list:
    """Run one read straight on the driver, on a connection of the API's pool: no session, no transaction, no ORM.
    About six times cheaper, so for the one question that is asked all the time (riders polling for offers)."""
    async with get_engine().connect() as connection:
        driver = (await connection.get_raw_connection()).driver_connection
        try:
            return await driver.fetch(statement, *args)
        except (PostgresError, InterfaceError, InternalClientError) as exc:  # it broke: say so like SQLAlchemy, for the 503
            raise OperationalError(statement, args, exc) from exc
