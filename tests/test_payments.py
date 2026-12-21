"""Payment webhook: signatures, replays, idempotency, and the accept-only-after-payment rule."""

import asyncio
import time

from sqlalchemy import update

from app.core.db import session_factory
from app.models import Restaurant
from app.payments.signature import signature_header
from tests.helpers import actors, auth, place, send_webhook, set_status, stale_header, webhook_body


async def test_valid_webhook_pays_and_confirms(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    r = await send_webhook(client, webhook_body(order["id"], order["total"]))
    assert r.status_code == 200
    assert r.json()["payment_status"] == "PAID" and r.json()["order_status"] == "ACCEPTED"


async def test_forged_signature_is_rejected(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    raw = webhook_body(order["id"], order["total"])
    r = await send_webhook(client, raw, signature_header("not-the-secret", raw))
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_SIGNATURE"
    tampered = raw.replace(b"payment.succeeded", b"payment.failed")
    r = await send_webhook(client, tampered, signature_header("whsec_aiopen_r2_test", raw))
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_SIGNATURE"
    order_now = (await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))).json()
    assert order_now["payment_status"] == "PENDING"


async def test_old_replayed_webhook_is_rejected(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    raw = webhook_body(order["id"], order["total"])
    r = await send_webhook(client, raw, stale_header(raw, 3600))
    assert r.status_code == 400 and r.json()["error"]["code"] == "STALE_WEBHOOK"


async def test_malformed_or_missing_signature(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    raw = webhook_body(order["id"], order["total"])
    for header in ("", "garbage", "t=abc,v1=00", "t=123"):
        r = await send_webhook(client, raw, header)
        assert r.status_code == 400 and r.json()["error"]["code"] == "MALFORMED_SIGNATURE", header


async def test_identical_replay_is_rejected_but_provider_retry_is_acknowledged(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    raw = webhook_body(order["id"], order["total"], event_id="evt_same")
    header = signature_header("whsec_aiopen_r2_test", raw)
    first = await send_webhook(client, raw, header)
    assert first.status_code == 200 and first.json()["duplicate"] is False
    replay = await send_webhook(client, raw, header)
    assert replay.status_code == 400 and replay.json()["error"]["code"] == "REPLAYED_WEBHOOK"
    # A genuine provider retry is re-signed with a new timestamp: acknowledged, and nothing happens twice.
    resigned = signature_header("whsec_aiopen_r2_test", raw, int(time.time()) + 1)
    retry = await send_webhook(client, raw, resigned)
    assert retry.status_code == 200 and retry.json()["duplicate"] is True
    events = (await client.get(f"/api/orders/{order['id']}/events", headers=auth(a["customers"][0]))).json()["events"]
    assert sum(e["type"] == "payment" for e in events) == 1


async def test_ten_identical_deliveries_at_once_take_effect_once(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    raw = webhook_body(order["id"], order["total"], event_id="evt_burst")
    header = signature_header("whsec_aiopen_r2_test", raw)
    responses = await asyncio.gather(*[send_webhook(client, raw, header) for _ in range(10)])
    processed = [r for r in responses if r.status_code == 200 and not r.json()["duplicate"]]
    assert len(processed) == 1
    events = (await client.get(f"/api/orders/{order['id']}/events", headers=auth(a["customers"][0]))).json()["events"]
    assert sum(e["type"] == "payment" for e in events) == 1


async def test_underpayment_does_not_confirm(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0], price=500)
    r = await send_webhook(client, webhook_body(order["id"], 10))
    assert r.json()["payment_status"] == "UNDERPAID" and r.json()["order_status"] == "PLACED"
    assert (await set_status(client, order, a["restaurants"][0], "ACCEPTED")).status_code == 409


async def test_manual_accept_restaurant_accepts_only_after_payment(client):
    a = await actors(client)
    rest = a["restaurants"][0]
    async with session_factory()() as s, s.begin():
        await s.execute(update(Restaurant).values(auto_accept=False))
    order = await place(client, a["customers"][0], rest)
    assert (await set_status(client, order, rest, "ACCEPTED")).json()["error"]["code"] == "PAYMENT_REQUIRED"
    r = await send_webhook(client, webhook_body(order["id"], order["total"]))
    assert r.json()["order_status"] == "PLACED" and r.json()["payment_status"] == "PAID"
    assert (await set_status(client, order, rest, "ACCEPTED")).status_code == 200


async def test_unknown_order_and_bad_json(client):
    raw = webhook_body("00000000-0000-0000-0000-000000000000", 10)
    assert (await send_webhook(client, raw)).status_code == 404
    junk = b"{not json"
    r = await send_webhook(client, junk)
    assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_PAYLOAD"
