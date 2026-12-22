"""Database connections: two fixed pools, one for the API and one for the dispatch worker.

Two, so that a crowd of polling riders can never take the connections that matching riders and orders needs.

Fixed, because a pool that opens extra connections when it is busy (SQLAlchemy's "overflow") throws them away right
after, and opening a connection costs Postgres far more than the query does. Under load that feeds on itself: the
busier we get, the more work we make. With a fixed pool a request waits a few milliseconds for its turn instead.

A connection that sat idle may have died unnoticed, so it is tried before use. One that was used moments ago is not:
SQLAlchemy's usual pre-ping would add three round trips to every single request.
"""

import time
from collections.abc import AsyncIterator

from sqlalchemy import event
from sqlalchemy.exc import DisconnectionError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings

TRY_AFTER_IDLE_SECONDS = 20

_engine: AsyncEngine | None = None
_worker_engine: AsyncEngine | None = None
_sessions: async_sessionmaker[AsyncSession] | None = None
_read_sessions: async_sessionmaker[AsyncSession] | None = None
_worker_sessions: async_sessionmaker[AsyncSession] | None = None
_worker_read_sessions: async_sessionmaker[AsyncSession] | None = None


def _create_engine(size: int, name: str, url: str | None) -> AsyncEngine:
    engine = create_async_engine(
        url or settings.database_url,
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
    global _engine, _worker_engine, _sessions, _read_sessions, _worker_sessions, _worker_read_sessions
    _engine = _create_engine(settings.db_pool_size, "tomato-api", url)
    _worker_engine = _create_engine(settings.db_worker_pool_size, "tomato-worker", url)  # connects when first used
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
    global _engine, _worker_engine, _sessions, _read_sessions, _worker_sessions, _worker_read_sessions
    for engine in (_engine, _worker_engine):
        if engine is not None:
            await engine.dispose()
    _engine = _worker_engine = _sessions = _read_sessions = _worker_sessions = _worker_read_sessions = None


async def get_session() -> AsyncIterator[AsyncSession]:
    """For requests that change something."""
    async with session_factory()() as session:
        yield session


async def get_read_session() -> AsyncIterator[AsyncSession]:
    """For requests that only look."""
    async with read_session_factory()() as session:
        yield session


async def fetch(statement: str, *args: object) -> list:
    """Run one read straight on the driver, on a connection of the API's pool: no session, no transaction, no ORM.
    About six times cheaper, so for the one question that is asked all the time (riders polling for offers)."""
    async with get_engine().connect() as connection:
        driver = (await connection.get_raw_connection()).driver_connection
        return await driver.fetch(statement, *args)
