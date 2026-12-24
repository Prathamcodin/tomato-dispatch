"""Tomato dispatch API: one deployable with clear modules.

  orders/     order API, state machine, idempotent creation
  restaurants/ menus, which set the prices
  payments/   signed webhook (HMAC, replay protection, idempotency)
  riders/     location pings (Redis GEO), offers, accept/decline
  dispatch/   queue-driven worker: nearest rider, 30 s offers, timeouts, surge, batching
  tracking/   realtime gateway (SSE) and the ETA model
  support/    AI support (Claude tool calls) and delay classification
  ops/        admin views and the public live map (test mode); eval/ the graders' test hook
"""

import asyncio
import contextlib
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import FileResponse, JSONResponse

from app import __version__
from app.auth.router import ensure_admin, ensure_viewer
from app.auth.router import router as auth_router
from app.core import metrics
from app.core.config import settings
from app.core.db import close_db, init_db, ping
from app.core.errors import NotFound, Unavailable, install_error_handlers
from app.core.logging import setup_logging
from app.core.middleware import BodyLimitMiddleware, RequestContextMiddleware
from app.core.redis import close_redis, get_redis, init_redis
from app.dispatch.worker import run_worker
from app.eval.faults import router as faults_router
from app.eval.router import router as eval_router
from app.ops.live import router as live_router
from app.ops.metrics import router as metrics_router
from app.ops.router import router as ops_router
from app.orders.router import router as orders_router
from app.payments.router import router as payments_router
from app.restaurants.router import router as restaurants_router
from app.riders.router import router as riders_router
from app.support import agent, reader
from app.support.router import router as support_router
from app.tracking.hub import hub, streams_end_when_told_to_stop

log = logging.getLogger("tomato")
PAGES = Path(__file__).parent / "pages"
KINDS = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".json": "application/json"}
# What the pages are made of. A list of the files there are, so no address can lead anywhere else.
PARTS = {path.relative_to(PAGES).as_posix() for path in PAGES.rglob("*") if path.suffix in (".js", ".css", ".json")}
# The ops page holds an admin's token, so nothing runs in it but our own script and the map library, and it can only
# talk to us. A second line of defence: map.js already shows what strangers typed as text, never as HTML.
OPS_POLICY = "; ".join(
    (
        "default-src 'none'",
        "script-src 'self' https://unpkg.com/leaflet@1.9.4/dist/leaflet.js",
        "style-src 'unsafe-inline' https://unpkg.com/leaflet@1.9.4/dist/leaflet.css",
        "img-src 'self' data: https://*.tile.openstreetmap.org https://unpkg.com/leaflet@1.9.4/dist/images/",
        "connect-src 'self'",
        "base-uri 'none'",
        "form-action 'none'",
        "frame-ancestors 'none'",
    )
)
# The other pages need nothing from anywhere else, not even the map library.
OWN_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def page_file(name: str, **headers: str) -> FileResponse:
    """One of our pages, or a part of one. Browsers keep no copy of it, so after an update no new page runs an old script."""
    return FileResponse(PAGES / name, media_type=KINDS[Path(name).suffix], headers={"Cache-Control": "no-store", **headers})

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


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging()
    init_db()
    init_redis()
    # Nothing here needs Redis to be up: orders and payments work without it, and the rest keeps trying.
    await hub.start(get_redis())
    try:
        await ensure_admin()
        await ensure_viewer()
    except Exception:
        log.exception("could not set up the admin account; the API still starts")
    if agent.configured():
        agent.get_client()
    await asyncio.to_thread(reader.reader)  # our own model, so that the first question does not wait for it
    stop = asyncio.Event()
    beside_the_api = [asyncio.create_task(metrics.flush_loop(get_redis(), stop), name="metrics")]
    if settings.worker_mode == "embedded":
        beside_the_api.append(asyncio.create_task(run_worker(stop), name="dispatch-worker"))
    log.info("api started", extra={"data": {"worker_mode": settings.worker_mode, "eval_mode": settings.eval_mode}})
    try:
        with streams_end_when_told_to_stop():
            yield
    finally:
        stop.set()
        for task in beside_the_api:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(task, timeout=10)
        await hub.stop()
        await close_redis()
        await close_db()


ERROR = {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}}
# Headers that a handler checks itself, so that a missing one gets an answer of its own (401 and 400, not 422).
REQUIRED_HEADERS = {("/api/payments/webhook", "post"): "X-Signature", ("/api/orders", "post"): "Idempotency-Key"}


def _documented_as_served(app: FastAPI) -> dict:
    """The generated schema, corrected where FastAPI cannot know what we really send:
    - every error, validation included, is {"error": {...}} (app/core/errors.py), never FastAPI's {"detail": [...]};
    - an error not listed for an operation (a 429, a 503 while a database is away) still has that shape: "default";
    - X-Signature and Idempotency-Key are required, although the handlers read them themselves."""
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(title=app.title, version=app.version, description=app.description, routes=app.routes)
    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            responses = operation.setdefault("responses", {})
            if "422" in responses:
                responses["422"] = {"description": "VALIDATION_ERROR: `details` names each field and what is wrong with it", "content": ERROR}
            if operation.get("security") and "401" not in responses:
                responses["401"] = {"description": "Missing, invalid or expired token", "content": ERROR}
            responses["default"] = {"description": "Any other error, in the same shape", "content": ERROR}
            for parameter in operation.get("parameters", []):
                if parameter["in"] == "header" and parameter["name"] == REQUIRED_HEADERS.get((path, method)):
                    parameter["required"] = True
    for unused in ("HTTPValidationError", "ValidationError"):
        schema["components"]["schemas"].pop(unused, None)
    app.openapi_schema = schema
    return schema


def create_app() -> FastAPI:
    app = FastAPI(
        title="Tomato Dispatch API",
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        strict_content_type=False,  # a JSON body without a content type is fine: there are no cookies to ride on
    )
    # The last one added is the outermost, so CORS headers are on every answer, errors included.
    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_body_bytes)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID", "Idempotent-Replayed", "Retry-After", "X-RateLimit-Limit", "X-RateLimit-Remaining"],
    )
    install_error_handlers(app)
    app.openapi = lambda: _documented_as_served(app)  # type: ignore[method-assign]

    app.include_router(auth_router)
    app.include_router(orders_router)
    app.include_router(payments_router)
    app.include_router(restaurants_router)
    app.include_router(riders_router)
    app.include_router(support_router)
    app.include_router(ops_router)
    app.include_router(metrics_router)
    if settings.eval_mode:
        app.include_router(eval_router)
        app.include_router(faults_router)
        app.include_router(live_router)

    @app.get("/", include_in_schema=False)
    async def root(request: Request) -> Response:
        """For people, a page to try it on. For programs, the same address says in JSON what is where."""
        if "text/html" in request.headers.get("accept", ""):
            return page_file("start.html", **{"Content-Security-Policy": OWN_POLICY, "Vary": "Accept"})
        where = {"docs": "/docs", "ops_map": "/ops", "health": "/health", **({"live_map": "/live"} if settings.eval_mode else {})}
        return JSONResponse({"name": "Tomato Dispatch API", "version": __version__, **where}, headers={"Vary": "Accept"})

    @app.get("/evening", include_in_schema=False)
    async def evening() -> FileResponse:
        """The same rush evening under the old rule and the new one (scripts/lab.py)."""
        return page_file("evening.html", **{"Content-Security-Policy": OWN_POLICY})

    @app.get("/pages/{name:path}", include_in_schema=False)
    async def page_part(name: str) -> FileResponse:
        if name not in PARTS:
            raise NotFound("Not found")
        return page_file(name)

    @app.get("/ops", include_in_schema=False)
    async def ops_map() -> FileResponse:
        """Live dispatch map for admins (the data endpoints it calls need an admin token)."""
        return page_file("ops.html", **{"Content-Security-Policy": OPS_POLICY})

    if settings.eval_mode:
        # The same page without a login; map.js sees the address and asks /api/live/map instead.
        app.get("/live", include_in_schema=False)(ops_map)

    @app.get("/healthz", tags=["Health"], summary="Liveness")
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz", tags=["Health"], summary="Readiness: database and Redis reachable")
    async def readyz() -> dict:
        started = time.perf_counter()
        checks = {"database": ping(), "redis": get_redis().ping()}
        results = await asyncio.gather(*[asyncio.wait_for(check, 3) for check in checks.values()], return_exceptions=True)
        failing = [name for name, result in zip(checks, results, strict=True) if isinstance(result, BaseException)]
        if failing:
            raise Unavailable(f"Not ready: {', '.join(failing)}", code="NOT_READY", details={"failing": failing})
        return {"status": "ready", "checked_in_ms": round((time.perf_counter() - started) * 1000, 1)}

    @app.get("/health", tags=["Health"], summary="The same for people: is everything there?")
    async def health() -> dict:
        ready = await readyz()
        return {"status": "ok", "database": "ok", "redis": "ok", "version": __version__, "checked_in_ms": ready["checked_in_ms"]}

    app.get("/ready", include_in_schema=False)(readyz)  # the address many try first
    return app


app = create_app()
