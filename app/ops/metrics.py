"""GET /metrics for Prometheus (or anything that reads its format), and GET /api/ops/health for people."""

import secrets

from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import keys
from app.core.config import settings
from app.core.db import get_read_session
from app.core.errors import Forbidden
from app.core.metrics import http_lines
from app.core.redis import get_redis
from app.core.security import Principal, bearer, current_principal, require_roles
from app.core.time import utcnow
from app.dispatch import queue, timing
from app.models import Order
from app.ops.health import find_problems, workers_alive
from app.riders.locations import online_rider_count

router = APIRouter(tags=["Ops (admin)"])


async def may_read_metrics(creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
    """METRICS_TOKEN, because a scraper cannot log in, or an admin's token."""
    if creds and settings.metrics_token and secrets.compare_digest(creds.credentials.encode(), settings.metrics_token.encode()):
        return
    if not (await current_principal(creds)).is_admin:
        raise Forbidden("Only admins and the monitoring may read this", code="FORBIDDEN_ROLE")


@router.get("/api/ops/health", summary="Is anything wrong? The checks the watchdog runs")
async def health(_: Principal = Depends(require_roles("admin"))) -> dict:
    """`problems` is empty when all is well. Each code has its own section in docs/RUNBOOK.md: what it means and what to do."""
    problems = await find_problems()
    return {"ok": not problems, "problems": [{"code": p.code, "message": p.message, "critical": p.critical} for p in problems]}


@router.get(
    "/metrics",
    response_class=PlainTextResponse,
    summary="Metrics in Prometheus format",
    dependencies=[Depends(may_read_metrics)],
)
async def metrics(session: AsyncSession = Depends(get_read_session)) -> PlainTextResponse:
    redis = get_redis()
    waiting, today = await queue.stats(redis), await redis.hgetall(keys.dispatch_counts(utcnow().date()))
    open_orders = await session.execute(
        select(Order.status, func.count()).where(Order.status.not_in(("DELIVERED", "CANCELLED"))).group_by(Order.status)
    )
    gauges = {
        "riders_online": await online_rider_count(redis),
        "dispatch_workers": await workers_alive(),
        "dispatch_orders_queued": waiting["orders_queued"],
        "dispatch_oldest_queued_seconds": waiting["oldest_queued_seconds"],
        "dispatch_orders_waiting_for_a_retry": waiting["delayed_retries"],
        **{f"dispatch_{name}_today": today.get(name, 0) for name in timing.COUNTED},
        **{f'orders_open{{status="{status}"}}': count for status, count in open_orders},
    }
    first = (await timing.summary(redis))["ready_to_first_offer_ms"] or {}
    gauges |= {f'dispatch_first_offer_ms{{share="{share}"}}': ms for share, ms in first.items()}
    lines = http_lines(await redis.hgetall(keys.HTTP_COUNTS))
    named: set[str] = set()
    for name, value in gauges.items():
        if (family := name.split("{")[0]) not in named:
            named.add(family)
            lines.append(f"# TYPE tomato_{family} gauge")
        lines.append(f"tomato_{name} {value}")
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")
