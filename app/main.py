"""Tomato dispatch API: one deployable with clear modules.

  orders/     order API, state machine, idempotent creation
  payments/   signed webhook (HMAC, replay protection, idempotency)
  riders/     location pings (Redis GEO), offers, accept/decline
  dispatch/   queue-driven worker: nearest rider, 30 s offers, timeouts, surge, batching
  tracking/   realtime gateway (SSE) and the ETA model
  support/    AI support (Claude tool calls) and delay classification
  ops/        admin views; eval/ the graders' test hook
"""

import asyncio
import contextlib
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from sqlalchemy import text

from app import __version__
from app.auth.router import ensure_admin
from app.auth.router import router as auth_router
from app.core.config import settings
from app.core.db import close_db, get_engine, init_db
from app.core.errors import install_error_handlers
from app.core.logging import setup_logging
from app.core.redis import close_redis, get_redis, init_redis
from app.dispatch.queue import ensure_group
from app.dispatch.worker import run_worker
from app.eval.router import router as eval_router
from app.ops.router import router as ops_router
from app.orders.router import router as orders_router
from app.payments.router import router as payments_router
from app.riders.router import router as riders_router
from app.support.router import router as support_router
from app.tracking.hub import hub

log = logging.getLogger("tomato")
OPS_PAGE = Path(__file__).parent / "ops" / "static" / "ops.html"

DESCRIPTION = """
Backend for **Tomato** food delivery: orders, payments, rider locations, dispatch, live tracking and AI support.

**Auth:** `Authorization: Bearer <JWT>`. Get tokens from `POST /api/auth/login`, `POST /api/auth/register`,
or (test mode) `POST /api/eval/actors`. Roles: customer, restaurant, rider, admin.

**Errors** always look like `{"error": {"code": "...", "message": "...", "details": ..., "request_id": "..."}}`.

**Order flow:** `PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED` (or `CANCELLED`).
Payment (signed webhook) must succeed before an order can be accepted. When it becomes READY, the dispatch
worker offers it to the nearest free rider for 30 seconds, then to the next one.

**Live tracking:** `GET /api/orders/{id}/track` is a Server-Sent Events stream (also `?token=` for EventSource).
"""


class RequestIdMiddleware:
    """Gives every request an id (or keeps the caller's X-Request-ID) and returns it in the response."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = dict(scope.get("headers") or []).get(b"x-request-id", b"").decode()[:100]
        request_id = incoming or uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_with_id(message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                message["headers"] = [*message["headers"], (b"x-request-id", request_id.encode())]
            await send(message)

        await self.app(scope, receive, send_with_id)


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    init_db()
    init_redis()
    redis = get_redis()
    await ensure_group(redis)
    await hub.start(redis)
    with contextlib.suppress(Exception):
        await ensure_admin()
    stop = asyncio.Event()
    worker_task = None
    if settings.worker_mode == "embedded":
        worker_task = asyncio.create_task(run_worker(stop), name="dispatch-worker")
    log.info("api started", extra={"data": {"worker_mode": settings.worker_mode, "eval_mode": settings.eval_mode}})
    try:
        yield
    finally:
        stop.set()
        if worker_task:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(worker_task, timeout=10)
        await hub.stop()
        await close_redis()
        await close_db()


def create_app() -> FastAPI:
    app = FastAPI(
        title="Tomato Dispatch API",
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "Idempotent-Replayed", "Retry-After", "X-RateLimit-Limit", "X-RateLimit-Remaining"],
    )
    app.add_middleware(RequestIdMiddleware)
    install_error_handlers(app)

    app.include_router(auth_router)
    app.include_router(orders_router)
    app.include_router(payments_router)
    app.include_router(riders_router)
    app.include_router(support_router)
    app.include_router(ops_router)
    if settings.eval_mode:
        app.include_router(eval_router)

    @app.get("/", include_in_schema=False)
    async def root() -> dict:
        return {"name": "Tomato Dispatch API", "version": __version__, "docs": "/docs", "ops_map": "/ops", "health": "/healthz"}

    @app.get("/ops", include_in_schema=False)
    async def ops_map() -> FileResponse:
        """Live dispatch map for admins (the data endpoints it calls need an admin token)."""
        return FileResponse(OPS_PAGE, media_type="text/html")

    @app.get("/healthz", tags=["Health"], summary="Liveness")
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz", tags=["Health"], summary="Readiness: database and Redis reachable")
    async def readyz() -> dict:
        started = time.perf_counter()
        async with get_engine().connect() as conn:
            await conn.execute(text("SELECT 1"))
        await get_redis().ping()
        return {"status": "ready", "checked_in_ms": round((time.perf_counter() - started) * 1000, 1)}

    return app


app = create_app()
