import asyncio
import logging
import time
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import settings
from app.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata
log = logging.getLogger("alembic.env")

# Several app instances may start at once; this advisory lock makes them migrate one at a time.
MIGRATION_LOCK_ID = 7_235_001


def run_migrations_offline() -> None:
    context.configure(url=settings.database_url, target_metadata=target_metadata, literal_binds=True, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


# During a deployment the version before this one still serves customers, so a change to a table can meet a query
# holding that table, or deadlock with it. Then nothing has changed yet (it is all one transaction): try again.
LOCK_TIMEOUT = "3s"  # and do not make those customers wait longer than this behind us
ATTEMPTS = 10
BUSY = ("40P01", "55P03")  # deadlock_detected, lock_not_available


def do_run_migrations(connection: Connection) -> None:
    connection.execute(text(f"SELECT pg_advisory_lock({MIGRATION_LOCK_ID})"))
    connection.commit()  # the lock belongs to the session and survives this
    try:
        for attempt in range(1, ATTEMPTS + 1):
            try:
                connection.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
                context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
                with context.begin_transaction():
                    context.run_migrations()
                connection.commit()
                return
            except DBAPIError as exc:
                connection.rollback()
                if getattr(exc.orig, "sqlstate", None) not in BUSY or attempt == ATTEMPTS:
                    raise
                log.warning("the tables are in use, trying again (%s of %s)", attempt, ATTEMPTS)
                time.sleep(1)
    finally:
        connection.rollback()
        connection.execute(text(f"SELECT pg_advisory_unlock({MIGRATION_LOCK_ID})"))


async def run_migrations_online() -> None:
    engine = create_async_engine(settings.database_url, poolclass=pool.NullPool)
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
        await connection.commit()
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
