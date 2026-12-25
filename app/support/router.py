import logging
import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import get_read_session
from app.core.errors import BadRequest, NotFound, TooManyRequests
from app.core.ratelimit import client_ip, rate_limit, take_token
from app.core.security import Principal, require_roles
from app.models import Order
from app.orders.service import get_order_for
from app.schemas import ErrorResponse, SupportAnswer, SupportAsk
from app.support import agent, fallback
from app.support.tools import SupportTools, load_context, order_ids_in
from app.support.understand import understand_beside
from app.support.words import language_of

router = APIRouter(prefix="/api/support", tags=["AI support"])
log = logging.getLogger("tomato.support")


async def _ai_budget_left(request: Request) -> bool:
    """One paid question from this address, and one from everybody's budget, if there are any left."""
    try:
        per_minute = settings.support_ai_per_address_per_minute
        await take_token("ai_address", client_ip(request), capacity=per_minute, per_minute=per_minute)
        await take_token("ai_all", "all", capacity=settings.support_ai_per_minute // 2, per_minute=settings.support_ai_per_minute)
    except TooManyRequests:
        return False
    return True


@router.post(
    "/ask",
    response_model=SupportAnswer,
    summary='Ask "where is my order?" or "why is it late?"',
    responses={400: {"model": ErrorResponse}, 403: {"model": ErrorResponse}, 404: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
)
async def ask(
    request: Request,
    body: SupportAsk,
    principal: Principal = Depends(require_roles("customer", "admin", "restaurant", changes_nothing=True)),
    session: AsyncSession = Depends(get_read_session),
    # Only a flood is refused. What the AI may be asked is limited by itself (_ai_budget_left): above that the answer is a plain one.
    _: None = Depends(rate_limit("support", capacity=60, per_minute=60)),
) -> dict:
    """A language model answers through tool calls over this order's real data (status, rider position, ETA, delay analysis),
    and every fact and number in its reply is checked against the database before you see it. `evidence` holds what
    the tools returned, so you can check the answer yourself. `source` says who wrote it: `gemini`, `groq`, or `fallback` (a
    plain one built from the same data). Ask in English, Hindi or Hinglish: the answer comes in the same language.
    Without an order_id, an order id inside the question counts, and otherwise a customer's most recent order is used."""
    named = order_ids_in(body.question)
    order_id = body.order_id or (uuid.UUID(named[0]) if named else None)
    if order_id:
        order = await get_order_for(session, principal, order_id)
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

    source, model, understood = "fallback", None, None
    try:
        if agent.configured() and not await _ai_budget_left(request):
            raise agent.SupportUnavailable("AI budget for now is used up")
        reply = await agent.ask_ai(body.question, tools)
        text, source, model = reply.text, reply.provider, reply.model
    except agent.SupportUnavailable as exc:
        log.info("support fallback", extra={"data": {"order_id": str(order.id), "why": str(exc)}})
        tools = SupportTools(ctx)
        reading = await understand_beside(body.question)
        text = fallback.answer(body.question, tools, reading=reading)
        understood = {"topics": list(reading.topics), "by": reading.by, "sure": reading.sure, "declined": list(reading.declined)}

    delay = tools.report
    return {
        "answer": text,
        "order_id": str(order.id),
        "status": order.status,
        "eta_minutes": delay["eta_minutes"],
        "delay": {k: delay[k] for k in ("is_late", "at_risk", "minutes_late", "promised_at", "primary", "reasons")},
        "tools_used": list(dict.fromkeys(tools.used)),
        "evidence": tools.results,
        "source": source,
        "language": language_of(body.question),
        "understood": understood,
        "model": model,
    }
