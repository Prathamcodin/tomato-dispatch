import logging

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.errors import BadRequest, NotFound
from app.core.ratelimit import rate_limit
from app.core.security import Principal, require_roles
from app.models import Order
from app.orders.service import get_order_for
from app.schemas import ErrorResponse, SupportAnswer, SupportAsk
from app.support import agent, fallback
from app.support.delays import classify
from app.support.tools import SupportTools, load_context

router = APIRouter(prefix="/api/support", tags=["AI support"])
log = logging.getLogger("tomato.support")


@router.post(
    "/ask",
    response_model=SupportAnswer,
    summary='Ask "where is my order?" or "why is it late?"',
    responses={400: {"model": ErrorResponse}, 403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
)
async def ask(
    body: SupportAsk,
    principal: Principal = Depends(require_roles("customer", "admin", "restaurant")),
    session: AsyncSession = Depends(get_session),
    _: None = Depends(rate_limit("support", capacity=10, per_minute=20)),
) -> dict:
    """Claude answers through tool calls over this order's real data (status, rider position, ETA, delay analysis).
    `status` in the response always comes straight from the database. Without the order_id, a customer's most
    recent order is used."""
    if body.order_id:
        order = await get_order_for(session, principal, body.order_id)
    elif principal.role == "customer":
        order = await session.scalar(
            select(Order).where(Order.customer_id == principal.id).order_by(Order.created_at.desc()).limit(1)
        )
        if order is None:
            raise NotFound("You have no orders yet", code="ORDER_NOT_FOUND")
    else:
        raise BadRequest("Pass the order_id you are asking about", code="ORDER_REQUIRED")

    ctx = await load_context(session, order)
    await session.close()
    tools = SupportTools(ctx)

    source, model = "claude", None
    try:
        reply = await agent.ask_claude(body.question, tools)
        text, model = reply.text, reply.model
        if agent.contradicts_status(text, order.status):
            log.warning("AI answer contradicted the real status; using fallback", extra={"data": {"order_id": str(order.id), "status": order.status}})
            raise agent.SupportUnavailable("contradiction")
    except agent.SupportUnavailable as exc:
        log.info("support fallback", extra={"data": {"order_id": str(order.id), "why": str(exc)}})
        tools.used.clear()
        text, source, model = fallback.answer(body.question, tools), "fallback", None

    delay = classify(ctx.order, ctx.events, ctx.rider, ctx.now)
    return {
        "answer": text,
        "order_id": str(order.id),
        "status": order.status,
        "eta_minutes": delay["eta_minutes"],
        "delay": {k: delay[k] for k in ("is_late", "at_risk", "minutes_late", "promised_at", "primary", "reasons")},
        "tools_used": list(dict.fromkeys(tools.used)),
        "source": source,
        "model": model,
    }
