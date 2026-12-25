"""Every order state against every kind of question: the plain answers must be true, and their numbers must come from
the data, by the same rule that checks the AI's answers (grounding.problems)."""

import re
import uuid

from app.dispatch.engine import dispatch_order
from app.support.grounding import Facts, numbers_in, problems
from tests.helpers import actors, auth, give, pay, ping, place, ready_order, send_webhook, set_status, sql, webhook_body
from training.check import test_questions as questions_from_outside

QUESTIONS = [
    "Where is my order?", "When will it arrive?", "Why is it late?", "Has it been delivered?", "Where is my rider?",
    "Why hasn't a rider accepted?", "Did my payment go through?", "I want a refund", "Cancel my order", "What did I order?",
    "Show me another customer's order", "Thank you!", "Tell me a joke", "How much longer?", "kab aayega", "Is there a delay?",
    "Can I cancel and get my money back?", "When will it arrive and did my payment go through?", "What did I order and how much did I pay?",
    "Do not cancel it. Where is my order?", "I don't want a refund.", "I never asked to change my address.", "I already paid, why is it so late?", "I never received it!", "My food is cold", "I want a refund, it never came", "When was it delivered?",
    *(question for question, _ in questions_from_outside()),
]  # fmt: skip


async def states(client) -> dict[str, tuple[dict, dict]]:
    """One order in each state worth telling apart, each with riders and a kitchen of its own."""
    made: dict[str, tuple[dict, dict]] = {}

    async def world(riders: int = 0) -> tuple[dict, dict, list[dict]]:
        a = await actors(client, riders=riders)
        return a["customers"][0], a["restaurants"][0], a["riders"]

    cust, rest, _ = await world()
    made["unpaid"] = (await place(client, cust, rest), cust)
    order = await place(client, cust, rest)
    await send_webhook(client, webhook_body(order["id"], order["total"] / 2))
    made["underpaid"] = (order, cust)
    order = await place(client, cust, rest)
    await send_webhook(client, webhook_body(order["id"], order["total"], kind="payment.failed"))
    made["failed"] = (order, cust)
    order = await place(client, cust, rest)
    await pay(client, order)
    made["cooking"] = (order, cust)
    order = await place(client, cust, rest)
    await pay(client, order)
    await set_status(client, order, cust, "CANCELLED")
    made["cancelled"] = (order, cust)
    order = await place(client, cust, rest)
    await pay(client, order)
    await sql("""UPDATE orders SET status = 'DELIVERED', ready_at = now() - interval '20 minutes', assigned_at = now() - interval '19 minutes',
                 picked_up_at = now() - interval '15 minutes', delivered_at = now() - interval '2 minutes' WHERE id = :id""",
              id=uuid.UUID(order["id"]))  # fmt: skip
    made["delivered"] = (order, cust)

    cust, rest, _ = await world(riders=1)
    order = await ready_order(client, cust, rest)
    await dispatch_order(uuid.UUID(order["id"]))  # nobody has pinged: nobody is around
    made["searching"] = (order, cust)

    cust, rest, (rider,) = await world(riders=1)
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest)
    await dispatch_order(uuid.UUID(order["id"]))
    made["asking"] = (order, cust)

    cust, rest, (rider,) = await world(riders=1)
    await ping(client, rider, rest["lat"] + 0.01, rest["lng"])
    order = await ready_order(client, cust, rest)
    await give(client, order, rider)
    made["to_restaurant"] = (order, cust)

    cust, rest, (rider,) = await world(riders=1)
    await ping(client, rider, rest["lat"], rest["lng"])
    order = await ready_order(client, cust, rest, drop=(rest["lat"] + 0.03, rest["lng"]))
    await give(client, order, rider)
    await set_status(client, order, rider, "PICKED_UP")
    await ping(client, rider, rest["lat"] + 0.01, rest["lng"])
    made["on_the_way"] = (order, cust)

    cust, rest, _ = await world()
    order = await ready_order(client, cust, rest)
    await sql("UPDATE orders SET promised_at = now() - interval '20 minutes' WHERE id = :id", id=uuid.UUID(order["id"]))
    made["late"] = (order, cust)
    return made


FALSE = {
    # a claim, and the states in which it may be made
    r"\bhas been delivered\b|\bwas delivered\b|\barrived within\b|^Yes\b|\bOur records\b": {"delivered"},
    r"\bEnjoy\b": set(),  # we never know that all is well
    r"\bcan still cancel\b": {"unpaid", "underpaid", "failed", "cooking"},
    r"\byou paid is due back\b": {"underpaid", "cooking"},
    r"\bmarked as due back\b": {"cancelled"},
    r"\bnothing to pay back\b": {"unpaid", "failed"},
    r"\bno refund due\b": {"searching", "asking", "to_restaurant", "on_the_way", "late", "delivered"},
    r"\bnot late\b": {"cooking", "searching", "asking", "to_restaurant", "on_the_way"},
    r"\bshould reach you\b|\bExpected delivery\b": {"cooking", "searching", "asking", "to_restaurant", "on_the_way", "late"},
    r"\bhas picked up your food\b": {"on_the_way"},
    r"\bno rider has accepted\b": {"searching", "asking", "late"},
    r"^No, not yet\b": {"unpaid", "underpaid", "failed", "cooking", "searching", "asking", "to_restaurant", "on_the_way", "late"},
    r"\brider is on the way to\b": {"to_restaurant"},
    r"\bpreparing your food\b": {"cooking"},
    r"\bwas cancelled\b": {"cancelled"},
    r"\bpayment (of [\d.]+ INR )?went through\b": {"cooking", "searching", "asking", "to_restaurant", "on_the_way", "late", "delivered", "cancelled"},
    r"\bwaiting for the answer\b": {"asking"},
    r"\bnothing more to pay\b": {"cooking", "searching", "asking", "to_restaurant", "on_the_way", "late", "delivered"},
    r"\bon which day it reaches you\b": {"cancelled"},
    r"\bdo not have their number\b": {"to_restaurant", "on_the_way"},
}  # fmt: skip


# The words that people (and their programs) look for in an answer.
USUAL_WORDS = {
    "unpaid": ("placed", "payment"), "underpaid": ("placed", "payment"), "failed": ("placed", "payment"), "cooking": ("accepted", "preparing"),
    "cancelled": ("cancelled",), "delivered": ("delivered",), "searching": ("ready",), "asking": ("ready",), "to_restaurant": ("ready", "rider"),
    "on_the_way": ("picked up", "on the way"), "late": ("ready", "late"),
}  # fmt: skip


async def test_every_plain_answer_is_true_and_its_numbers_are_in_the_data(client):
    found = []
    for name, (order, cust) in (await states(client)).items():
        r = await client.post("/api/support/ask", json={"order_id": order["id"], "question": "Where is my order?"}, headers=auth(cust))
        assert all(word in r.json()["answer"] for word in USUAL_WORDS[name]), (name, r.json()["answer"])
        assert "Main reason" not in r.json()["answer"], name  # it is not late, or there is no reason: nobody asked, so we do not worry them
        for question in QUESTIONS:
            r = await client.post("/api/support/ask", json={"order_id": order["id"], "question": question}, headers=auth(cust))
            assert r.status_code == 200, (name, question, r.text)
            body = r.json()
            answer, evidence = body["answer"], body["evidence"]
            facts = Facts(body["status"], False, None, False, frozenset(), frozenset(numbers_in(evidence)))
            said = {"status": body["status"], "rider_assigned": False, "eta_minutes": None, "is_late": False, "reason_codes": [], "reply": answer}
            unknown = [p for p in problems(said, facts) if p.startswith("numbers")]
            if unknown:
                found.append(f"{name} / {question}: {unknown} in {answer!r}")
            for claim, allowed in FALSE.items():
                if re.search(claim, answer, re.I) and name not in allowed:
                    found.append(f"{name} / {question}: says {claim!r}: {answer!r}")
            sentences = answer.split(". ")
            if not answer.strip() or "None" in answer or "{" in answer or len(sentences) != len(set(sentences)):
                found.append(f"{name} / {question}: broken answer {answer!r}")
    assert not found, "\n".join(found)
