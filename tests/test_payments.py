"""Payment webhook: signatures, replays, idempotency, and the accept-only-after-payment rule."""

import asyncio
import contextlib
import json
import time
import uuid

from sqlalchemy import update

from app.core.config import settings
from app.core.db import session_factory
from app.models import Restaurant
from app.payments import service
from app.payments.signature import signature_header
from tests.helpers import actors, an_admin, auth, place, send_webhook, set_status, stale_header, webhook_body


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
    assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_SIGNATURE"
    tampered = raw.replace(b"payment.succeeded", b"payment.failed")
    r = await send_webhook(client, tampered, signature_header("whsec_aiopen_r2_test", raw))
    assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_SIGNATURE"
    order_now = (await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))).json()
    assert order_now["payment_status"] == "PENDING"


async def test_old_replayed_webhook_is_rejected(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    raw = webhook_body(order["id"], order["total"])
    r = await send_webhook(client, raw, stale_header(raw, 3600))
    assert r.status_code == 401 and r.json()["error"]["code"] == "STALE_WEBHOOK"
    assert 3600 <= r.json()["error"]["details"]["age_seconds"] < 3660  # so that the provider sees that a clock is wrong


async def test_malformed_or_missing_signature(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    raw = webhook_body(order["id"], order["total"])
    for header in ("", "garbage", "t=abc,v1=00", "t=123"):
        r = await send_webhook(client, raw, header)
        assert r.status_code == 401 and r.json()["error"]["code"] == "MALFORMED_SIGNATURE", header


async def test_a_copy_changes_nothing_and_its_signature_says_who_sent_it(client):
    """A provider who never got our answer signs again, with the time of now: that is a retry, and an error would make it try
    for ever. The very same signature is a recording of a request, played again."""
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    raw, now = webhook_body(order["id"], order["total"], event_id="evt_same"), int(time.time())
    first = await send_webhook(client, raw, signature_header("whsec_aiopen_r2_test", raw, now))
    assert first.status_code == 200 and first.json()["duplicate"] is False
    for _ in range(2):
        replay = await send_webhook(client, raw, signature_header("whsec_aiopen_r2_test", raw, now))
        assert replay.status_code == 409 and replay.json()["error"]["code"] == "WEBHOOK_REPLAYED"
        retry = await send_webhook(client, raw, signature_header("whsec_aiopen_r2_test", raw, now + 1))
        assert retry.status_code == 200 and retry.json()["duplicate"] is True and retry.json()["payment_status"] == "PAID"
    seen = (await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))).json()
    assert (seen["amount_paid"], seen["refund_due"], seen["status"]) == (order["total"], 0, "ACCEPTED")
    events = (await client.get(f"/api/orders/{order['id']}/events", headers=auth(a["customers"][0]))).json()["events"]
    assert sum(e["type"] == "payment" for e in events) == 1


async def test_when_our_answer_got_lost_the_sender_learns_that_we_have_the_payment(client):
    """Many HTTP libraries send a request again by themselves, byte for byte, when no answer comes. To us that looks like a recording and is
    refused, but the refusal has to say that the payment is processed. Signed anew, the event also gets to know what came of it."""
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    raw, now = webhook_body(order["id"], order["total"], event_id="evt_lost"), int(time.time())
    assert (await send_webhook(client, raw, signature_header("whsec_aiopen_r2_test", raw, now))).status_code == 200  # and nobody hears it
    same_bytes = await send_webhook(client, raw, signature_header("whsec_aiopen_r2_test", raw, now))
    assert same_bytes.status_code == 409 and same_bytes.json()["error"]["details"] == {"event_id": "evt_lost", "duplicate": True}
    signed_anew = await send_webhook(client, raw, signature_header("whsec_aiopen_r2_test", raw, now + 1))
    assert signed_anew.status_code == 200
    assert (signed_anew.json()["duplicate"], signed_anew.json()["outcome"], signed_anew.json()["payment_status"]) == (True, "paid_and_accepted", "PAID")
    seen = (await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))).json()
    assert (seen["amount_paid"], seen["refund_due"]) == (order["total"], 0)


async def test_what_broke_off_before_it_was_saved_can_be_sent_again_as_it_is(client, monkeypatch):
    """The server dies in the middle of a payment. Then nothing of it is left, not even the event's id, so the same bytes are no copy."""
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    raw = webhook_body(order["id"], order["total"], event_id="evt_broken")
    header = signature_header("whsec_aiopen_r2_test", raw)

    async def dies(*_, **__):
        raise ConnectionResetError("the server died")

    with monkeypatch.context() as patched:
        patched.setattr(service, "apply_transition", dies)  # the money is counted already, and not committed
        with contextlib.suppress(ConnectionResetError):
            assert (await send_webhook(client, raw, header)).status_code >= 500
    seen = (await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))).json()
    assert (seen["amount_paid"], seen["payment_status"], seen["status"]) == (0, "PENDING", "PLACED")
    again = await send_webhook(client, raw, header)
    assert again.status_code == 200 and again.json()["duplicate"] is False
    seen = (await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))).json()
    assert (seen["amount_paid"], seen["payment_status"], seen["status"]) == (order["total"], "PAID", "ACCEPTED")


async def test_the_pretend_payment_works_in_test_mode_and_nowhere_else(client, monkeypatch):
    a = await actors(client, customers=2)
    cust, other = a["customers"]
    order = await place(client, cust, a["restaurants"][0])

    async def pretend(who: dict):
        return await client.post("/api/payments/mock/pay", json={"order_id": order["id"]}, headers=auth(who))

    monkeypatch.setattr(settings, "eval_mode", False)  # as on a real server: nobody eats for free there
    assert [(await pretend(who)).status_code for who in (cust, an_admin())] == [404, 404]
    assert (await client.get(f"/api/orders/{order['id']}", headers=auth(cust))).json()["payment_status"] == "PENDING"
    monkeypatch.setattr(settings, "eval_mode", True)
    assert (await pretend(other)).status_code == 403
    assert (await pretend(cust)).json()["payment_status"] == "PAID"


async def test_ten_identical_deliveries_at_once_take_effect_once(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    raw = webhook_body(order["id"], order["total"], event_id="evt_burst")
    header = signature_header("whsec_aiopen_r2_test", raw)
    responses = await asyncio.gather(*[send_webhook(client, raw, header) for _ in range(10)])
    assert sorted(r.status_code for r in responses) == [200] + [409] * 9
    assert {r.json()["error"]["code"] for r in responses if r.status_code == 409} == {"WEBHOOK_REPLAYED"}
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
    for junk in (b"{not json", b"[" * 100_000, b'{"id":' * 40_000 + b"1" + b"}" * 40_000, b'"text"', b"null"):
        r = await send_webhook(client, junk)
        assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_PAYLOAD", junk[:20]


async def test_nonsense_never_crashes_the_webhook_and_never_pays(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0], price=500)

    async def body(amount: object, **event: object) -> tuple[int, str]:
        raw = json.dumps({"id": f"evt_{uuid.uuid4().hex}", "type": "payment.succeeded",
                          "data": {"order_id": order["id"], "amount": amount}, **event}).encode()
        r = await send_webhook(client, raw)
        return r.status_code, r.json().get("error", {}).get("code", "")

    for amount in (None, "abc", True, -1, float("nan"), float("inf"), 1e30, [], {}):
        assert await body(amount) == (400, "INVALID_PAYLOAD"), amount
    for event_id in ("", "a\u0000b", "x" * 300):
        assert await body(500, id=event_id) == (400, "INVALID_PAYLOAD"), event_id
    raw = webhook_body(order["id"], 500)
    for forged in (b"t=123,v1=\xe9\xe9", f"t={int(time.time())},v1=".encode() + b"\xff" * 64, b"t=-5,v1=aa", b"t=1e9,v1=aa"):
        r = await client.post("/api/payments/webhook", content=raw, headers={b"X-Signature": forged})
        assert r.status_code == 401, (forged, r.text)
    now = (await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))).json()
    assert now["status"] == "PLACED" and now["payment_status"] == "PENDING"


async def test_two_part_payments_add_up(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0], price=500)
    assert (await send_webhook(client, webhook_body(order["id"], 200))).json()["payment_status"] == "UNDERPAID"
    r = await send_webhook(client, webhook_body(order["id"], 300))
    assert r.json()["payment_status"] == "PAID" and r.json()["order_status"] == "ACCEPTED"


async def test_cancelling_a_paid_order_marks_the_refund(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    paid, unpaid = [await place(client, cust, rest) for _ in range(2)]
    await send_webhook(client, webhook_body(paid["id"], paid["total"]))
    assert (await set_status(client, paid, rest, "CANCELLED")).json()["payment_status"] == "REFUND_DUE"
    assert (await set_status(client, unpaid, cust, "CANCELLED")).json()["payment_status"] == "PENDING"
    # Money that arrives after the cancellation is owed back too, and a failed attempt later does not hide that.
    late = await send_webhook(client, webhook_body(unpaid["id"], unpaid["total"]))
    assert late.json()["payment_status"] == "REFUND_DUE" and late.json()["order_status"] == "CANCELLED"
    for amount in (unpaid["total"], None):  # nothing was paid, so nobody has to say how much
        failed = await send_webhook(client, webhook_body(unpaid["id"], amount, kind="payment.failed"))
        assert failed.status_code == 200, failed.text
    assert failed.json()["payment_status"] == "REFUND_DUE"
    overview = (await client.get("/api/ops/overview", headers=auth(an_admin()))).json()
    assert overview["refunds_due"] == 2


async def test_a_fraction_of_a_paisa_is_refused_not_rounded_up_to_the_price(client):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0], price=100)
    # Written into the JSON by hand: a float would already have rounded the longest one to 100.
    for amount in ("99.999", "99.995", "99.99999999999999999999", '"99.999"', "100.001", "1e-400", "1e99999999999999999999"):
        raw = webhook_body(order["id"], 0).replace(b'"amount": 0', f'"amount": {amount}'.encode())
        r = await send_webhook(client, raw)
        assert r.status_code == 400 and r.json()["error"]["code"] == "INVALID_PAYLOAD", (amount, r.text)
    now = (await client.get(f"/api/orders/{order['id']}", headers=auth(a["customers"][0]))).json()
    assert now["status"] == "PLACED" and now["payment_status"] == "PENDING"
    raw = webhook_body(order["id"], 0).replace(b'"amount": 0', b'"amount": 100.000')  # the same money, just written longer
    assert (await send_webhook(client, raw)).json()["payment_status"] == "PAID"


async def test_money_paid_twice_or_too_much_is_flagged_for_a_refund(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    twice, too_much, exact, in_parts = [await place(client, cust, rest, price=100) for _ in range(4)]
    for order, amounts in ((twice, (100, 100)), (too_much, (5000,)), (exact, (100,)), (in_parts, (60, 50.5))):
        for amount in amounts:
            r = await send_webhook(client, webhook_body(order["id"], amount))
            assert r.status_code == 200
        assert r.json()["payment_status"] == "PAID" and r.json()["order_status"] == "ACCEPTED"  # the food still comes

    async def money(order: dict) -> tuple[float, float]:
        seen = (await client.get(f"/api/orders/{order['id']}", headers=auth(cust))).json()
        return seen["amount_paid"], seen["refund_due"]

    assert [await money(o) for o in (twice, too_much, exact, in_parts)] == [(200, 100), (5000, 4900), (100, 0), (110.5, 10.5)]
    overview = (await client.get("/api/ops/overview", headers=auth(an_admin()))).json()
    assert overview["refunds_due"] == 3 and overview["refund_amount_due"] == 5010.5
    listed = (await client.get("/api/orders?refund_due=true", headers=auth(an_admin()))).json()["orders"]
    assert {o["id"] for o in listed} == {twice["id"], too_much["id"], in_parts["id"]}
    # Cancelling owes them everything they paid, not just the extra. And nothing to somebody who has not paid.
    assert (await set_status(client, twice, rest, "CANCELLED")).json()["refund_due"] == 200
    unpaid = await place(client, cust, rest, price=100)
    assert (await set_status(client, unpaid, cust, "CANCELLED")).json()["refund_due"] == 0
    listed = (await client.get("/api/orders?refund_due=true", headers=auth(an_admin()))).json()["orders"]
    assert {o["id"] for o in listed} == {twice["id"], too_much["id"], in_parts["id"]}


async def test_an_event_id_that_was_used_for_another_payment_is_refused(client):
    a = await actors(client)
    cust, rest = a["customers"][0], a["restaurants"][0]
    first, second = [await place(client, cust, rest) for _ in range(2)]
    now = int(time.time())

    async def send(raw: bytes, seconds: int = 0):
        return await send_webhook(client, raw, signature_header("whsec_aiopen_r2_test", raw, now + seconds))

    assert (await send(webhook_body(first["id"], 100, "evt_1"))).json()["payment_status"] == "PAID"
    for order, amount, kind in ((second, 100, "payment.succeeded"), (first, 99, "payment.succeeded"),
                                (first, 100, "payment.failed"), (first, 100, "payout.sent")):
        r = await send_webhook(client, webhook_body(order["id"], amount, "evt_1", kind=kind))
        assert r.status_code == 409 and r.json()["error"]["code"] == "EVENT_ID_REUSED", (amount, kind)
    copy = await send(webhook_body(first["id"], 100, "evt_1"), 1)
    assert copy.status_code == 200 and copy.json()["duplicate"] is True
    seen = (await client.get(f"/api/orders/{second['id']}", headers=auth(cust))).json()
    assert seen["payment_status"] == "PENDING"  # not lost in silence: the provider got an error, and a new event pays it
    assert (await send_webhook(client, webhook_body(second["id"], 100, "evt_2"))).json()["payment_status"] == "PAID"
    for again in range(2):  # events we do not handle may repeat as well
        r = await send(webhook_body(first["id"], 1, "evt_3", kind="payout.sent"), again)
        assert r.status_code == 200 and (r.json()["received"], r.json()["outcome"]) == (True, "ignored")
