import json
import uuid

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import get_session
from app.core.errors import NotFound
from app.core.security import Principal, current_principal
from app.orders.service import get_order_for
from app.payments import service, signature
from app.schemas import ErrorResponse, MockPayIn, WebhookOut

router = APIRouter(prefix="/api/payments", tags=["Payments"])


@router.post(
    "/webhook",
    response_model=WebhookOut,
    summary="Payment provider webhook (signed)",
    responses={
        400: {"model": ErrorResponse, "description": "INVALID_PAYLOAD"},
        401: {
            "model": ErrorResponse,
            "description": "INVALID_SIGNATURE (forged), STALE_WEBHOOK (an old request replayed) or MALFORMED_SIGNATURE",
        },
        404: {"model": ErrorResponse, "description": "Unknown order"},
        409: {
            "model": ErrorResponse,
            "description": "WEBHOOK_REPLAYED: this very request was processed before (details.duplicate is true), so there is no need to send it again. EVENT_ID_REUSED: the id belongs to a different payment",
        },
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "example": {
                        "id": "evt_123",
                        "type": "payment.succeeded",
                        "data": {"order_id": "3f0e4c7e-8a4b-4f43-9a7e-2a1f6b0c9d11", "amount": 240.0},
                    }
                }
            },
        }
    },
)
async def payment_webhook(
    request: Request,
    session: AsyncSession = Depends(get_session),
    x_signature: str | None = Header(default=None, alias="X-Signature"),
) -> dict:
    """Header `X-Signature: t=<unix seconds>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`.
    The signature is checked against the raw bytes of the body. Each event id takes effect once. The provider sending it again,
    signed anew, gets 200 with `"duplicate": true`; an exact copy of a request that was processed gets 409 with
    `"duplicate": true` in its details. Neither changes anything, and both mean that we have the payment. Money that is too much is kept as the order's `refund_due`."""
    raw_body = await request.body()
    return await service.process_webhook(session, raw_body, x_signature)


@router.post(
    "/mock/pay",
    response_model=WebhookOut,
    summary="Demo only: have the mock provider pay an order (EVAL_MODE)",
    responses={404: {"model": ErrorResponse}},
)
async def mock_pay(
    body: MockPayIn,
    principal: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Builds a real `payment.succeeded` event, signs it with the webhook secret and sends it through
    exactly the same verification path as the webhook. Handy from /docs."""
    if not settings.eval_mode:
        raise NotFound("Not found")
    order = await get_order_for(session, principal, body.order_id)
    await session.close()
    event = {
        "id": f"evt_mock_{uuid.uuid4().hex}",
        "type": "payment.succeeded",
        "data": {"order_id": str(order.id), "amount": float(body.amount if body.amount is not None else order.total)},
    }
    raw = json.dumps(event).encode()
    header = signature.signature_header(settings.webhook_secret, raw)
    return await service.process_webhook(session, raw, header)
