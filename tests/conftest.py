"""Integration tests run against real Postgres and Redis (docker compose up -d postgres redis).

They use their own database (tomato_test) and Redis DB 15, so they never touch dev data.
"""

import asyncio
import os

os.environ.update(
    {
        "ENVIRONMENT": "test",
        "DATABASE_URL": os.environ.get("TEST_DATABASE_URL", "postgresql+asyncpg://tomato:tomato@localhost:5433/tomato_test"),
        "REDIS_URL": os.environ.get("TEST_REDIS_URL", "redis://localhost:6380/15"),
        "EVAL_MODE": "true",
        "WORKER_MODE": "off",
        "RATE_LIMIT_ENABLED": "false",
        "SUPPORT_ENABLED": "false",
        "GEMINI_API_KEY": "",
        "GROQ_API_KEY": "",
        "ADMIN_EMAIL": "",
        "ADMIN_PASSWORD": "",
        "LOG_LEVEL": "WARNING",
    }
)

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.db import get_engine  # noqa: E402
from app.core.redis import get_redis  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Base  # noqa: E402

TABLES = ("refresh_tokens", "payment_events", "idempotency_keys", "order_events", "offers", "orders", "riders", "restaurants", "customers", "users")
# Not TRUNCATE: that makes new files for every table and index. It took 0.4 s before every single test, and this takes 2 ms.
EMPTY_ALL = text(f"DO $$ BEGIN {' '.join(f'DELETE FROM {table};' for table in TABLES)} END $$")


@pytest.fixture(scope="session", autouse=True)
def database() -> None:
    async def setup() -> None:
        url = settings.database_url
        base, name = url.rsplit("/", 1)
        admin = create_async_engine(f"{base}/postgres", isolation_level="AUTOCOMMIT")
        async with admin.connect() as conn:
            if not await conn.scalar(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}):
                await conn.execute(text(f'CREATE DATABASE "{name}"'))
        await admin.dispose()
        engine = create_async_engine(url)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        await engine.dispose()

    asyncio.run(setup())


@pytest.fixture
async def client():
    async with app.router.lifespan_context(app):
        async with get_engine().begin() as conn:
            await conn.execute(EMPTY_ALL)
        await get_redis().flushdb()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=30) as c:
            yield c
