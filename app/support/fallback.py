"""Plain answers built only from the tool data, for when Claude is unavailable or its answer fails a check.

Two steps: what is the question about (topic_of), then a sentence for that topic followed by where the order stands.
The words of the question only choose which facts are told. They never become facts: "my order was delivered, right?"
gets "No, not yet" as long as the database says so.
"""

import re

from app.support.tools import SupportTools

# The first topic that matches wins, so the more particular ones come first. A few Hindi words are here because
# customers in India mix them in ("mera order kahan hai", "kab aayega").
RIDER = r"(rider|driver|courier|delivery (guy|boy|man|person|partner|agent|executive))s?"
TOPICS: list[tuple[str, re.Pattern[str]]] = [
    (topic, re.compile(pattern, re.I))
    for topic, pattern in (
        ("someone_else", r"\b(some(one|body) else|(an)?other (customer|person|user|people)|other (customers|people|users)|every(one|body)|"
                         r"(friend|neighbou?r|brother|sister|roommate|colleague)'?s|all (the )?orders|other orders)\b"),
        ("refund", r"\b(refund\w*|money back|paisa wapas)\b"),
        ("cancel", r"\bcancel\w*\b"),
        ("payment", r"\b(pay|paid|payment|charged?|bill|total|cost|price|amount|how much(?! (longer|more|time)))\b"),
        ("finding_rider", rf"\b(no|any|find\w*|found|assign\w*|accept\w*|declin\w*|reject\w*|get|got)\b.*\b{RIDER}\b|"
                          rf"\b{RIDER}\b.*\b(accept\w*|assign\w*|found|declin\w*|reject\w*|yet)\b|"
                          r"\b(any ?one|no ?one|nobody|some ?one)\b.*\b(accept\w*|pick\w* (it )?up|tak(e|ing) (it|my order))"),
        ("late", r"\b(late|delay\w*|slow|why|stuck|overdue|taking (so|too|very|this) long|so long|too long|kyu|kyun|kyon|der)\b"),
        ("when", r"\b(when|how (long|soon|much (longer|more|time)|many (more )?min\w*)|eta|what time|time left|minutes?|kab|kitni der)\b"),
        ("delivered", r"\b(delivered|arrived?|received?|here yet|reached|mila|pahunch\w*)\b"),
        ("rider", rf"\b{RIDER}\b|\bwho\b.*\bdeliver"),
        ("items", r"\b(items?|what did i order|what('s| is) in|which (food|dish\w*)|contents)\b"),
        ("thanks", r"^\W*(thanks?( you)?|thank u|ty|ok(ay)?|great|cool|hi|hello|hey|namaste)\W*$"),
        ("where", r"\b(where\w*|status|track\w*|update|happening|going on|order|food|delivery|parcel|meal|kahan|kaha|kidhar|khana)\b"),
    )
]  # fmt: skip


def topic_of(question: str) -> str:
    if re.search(r"\b(kitni der|how long (will|until|till|before|does|is it going))\b", question, re.I) and not re.search(r"\b(why|late)\b", question, re.I):
        return "when"
    return next((topic for topic, pattern in TOPICS if pattern.search(question)), "other")


def _in_minutes(minutes: int) -> str:
    return "in about a minute" if minutes <= 1 else f"in about {minutes} minutes"


def _minutes(minutes: int) -> str:
    return "less than a minute" if minutes < 1 else "about a minute" if minutes == 1 else f"about {minutes} minutes"


def _inline(sentence: str) -> str:
    """Lower-case the first letter to use it inside a sentence, but leave "GPS" alone."""
    return sentence if sentence[:2].isupper() else sentence[:1].lower() + sentence[1:]


def _join(*sentences: str) -> str:
    return " ".join(sentence for sentence in sentences if sentence)


# ---------- the facts, one sentence each ----------


def _where(tools: SupportTools) -> str:
    """Where the order stands."""
    order = tools.run("get_order_status")
    status, restaurant, payment = order["status"], order["restaurant"], order["payment_status"]
    if status == "PLACED":
        return {
            "PAID": f"Your payment went through and we are waiting for {restaurant} to confirm the order.",
            "UNDERPAID": "We have your order, but the payment did not cover the total, so the restaurant has not started it yet.",
            "FAILED": "We have your order, but the payment did not go through, so the restaurant has not started it yet.",
        }.get(payment, "We have your order and are waiting for the payment to be confirmed. The restaurant starts cooking once it is.")
    if status == "ACCEPTED":
        return f"{restaurant} is preparing your food."
    if status == "DELIVERED":
        return "Your order has been delivered."
    if status == "CANCELLED":
        return "This order was cancelled" + (f" ({order['cancel_reason']})." if order["cancel_reason"] else ".")
    if status == "READY" and not order["rider_assigned"]:
        return f"Your food is ready at {restaurant} and we are assigning a rider to collect it."
    return _rider(tools)


def _rider(tools: SupportTools) -> str:
    """Where the rider of a READY or PICKED_UP order is."""
    order, rider = tools.run("get_order_status"), tools.run("get_rider_location")
    known = rider.get("location_known")
    if order["status"] == "READY":
        where = f", about {rider['km_to_restaurant']:.1f} km away from it" if known else ""
        text = f"Your food is ready and your rider is on the way to {order['restaurant']}{where}."
    else:
        where = f" and is about {rider['km_to_customer']:.1f} km from you" if known else ""
        text = f"Your rider has your food{where}."
    if not known:
        return text + " We have no location from their phone right now."
    if not rider["online"]:
        text += f" That is the last position we have: their phone has not sent one for {_minutes(int((rider['seconds_since_last_update'] or 0) // 60))}."
    return text


def _when(tools: SupportTools) -> str:
    eta = tools.run("get_eta")
    if eta["eta_minutes"] is None or eta["status"] in ("PLACED", "DELIVERED", "CANCELLED"):
        return ""
    return f"It should reach you {_in_minutes(eta['eta_minutes'])}."


def _lateness(tools: SupportTools) -> str:
    """Is it late, and why? Empty for an order that is on time and has nothing slowing it down."""
    delay = tools.run("get_delay_analysis")
    status, late = delay["status"], delay["minutes_late"]
    if status == "CANCELLED":
        return ""
    text = ""
    if status == "DELIVERED":
        if not delay["is_late"]:
            return "Your order has been delivered, and it arrived within the time we promised."
        text = f"Your order was delivered {_minutes(late)} later than we promised, and we are sorry about that."
    elif delay["is_late"]:
        text = f"It is running {_minutes(late)} late, and we are sorry about that."
    elif delay["at_risk_of_being_late"]:
        text = "It may arrive later than we promised."
    if delay["reasons"]:
        main = delay["reasons"][0]
        text = _join(text, f"Main reason: {_inline(main['reason'])} ({_inline(main['evidence'])}).")
    return text


def _on_time(tools: SupportTools) -> str:
    eta = tools.run("get_eta")
    if eta["status"] == "PLACED":
        return "That is the only thing it is waiting for."
    if eta["promised_in_minutes"] and not eta["at_risk_of_being_late"]:
        return f"It is not late: we promised it {_in_minutes(eta['promised_in_minutes'])}."
    return ""


def _finding_rider(tools: SupportTools) -> str:
    """How the search for a rider is going, or went."""
    search = tools.run("get_dispatch_history")
    status, restaurant = search["status"], tools.run("get_order_status")["restaurant"]
    if status in ("PLACED", "ACCEPTED"):
        return "We look for a rider as soon as the food is ready, and it is not ready yet."
    asked, timed_out, declined = search["offers_made"], search["offers_timed_out"], search["offers_declined"]
    outcomes = [f"{timed_out} did not answer in time" if timed_out else "", f"{declined} declined" if declined else ""]
    unanswered = " and ".join(o for o in outcomes if o)
    if search["rider_assigned"]:
        return "A rider has accepted your order" + (f"; before that, {unanswered}." if unanswered else ".")
    if status == "CANCELLED":
        return ""
    text = f"Your food has been ready at {restaurant} for {_minutes(search['minutes_since_ready'] or 0)}, and no rider has accepted it yet."
    if unanswered:
        text += f" So far {unanswered}."
    if search["waiting_for_an_answer"]:
        text += " We have asked a rider just now and are waiting for the answer."
    elif not asked:
        text += " There was no free rider in range so far; we keep looking." if search["found_nobody_free_in_range"] else " We are looking for one now."
    else:
        text += " We are asking the next one."
    return text


def _payment(tools: SupportTools) -> str:
    order = tools.run("get_order_status")
    total = f"{order['total']:.2f} {order['currency']}"
    return {
        "PAID": f"Your payment of {total} went through.",
        "UNDERPAID": f"Your payment did not cover the total of {total}.",
        "FAILED": f"Your payment of {total} did not go through.",
        "REFUND_DUE": "Your payment went through.",
    }.get(order["payment_status"], f"The total is {total}, and we have not received the payment yet.")


def _refund(tools: SupportTools) -> str:
    order = tools.run("get_order_status")
    if order["refund_due"]:
        return f"{order['refund_due']:.2f} {order['currency']} is marked as due back to you for this order."
    return "There is no refund due on this order."


# ---------- the answer ----------


def answer(question: str, tools: SupportTools) -> str:
    topic = topic_of(question)
    status = tools.run("get_order_status")["status"]
    where = _where(tools)
    if tools.names_another_order(question):
        topic = "someone_else"

    if topic == "someone_else":
        return _join("I can only talk about this one order, not about anybody else's.", where, _when(tools))
    if topic == "thanks":
        return _join("Happy to help!", where, _when(tools))
    if topic == "other":
        return _join("I can only help with this order's status and delivery.", where, _when(tools))
    if topic == "refund":
        return _join(_refund(tools), where)
    if topic == "payment":
        owed = _refund(tools) if tools.run("get_order_status")["refund_due"] else ""
        return _join(_payment(tools), owed, "" if status == "PLACED" else where)
    if topic == "cancel":
        if status in ("CANCELLED", "DELIVERED"):
            return where
        can = "You can still cancel it from the order itself; I cannot do that here." if status in ("PLACED", "ACCEPTED") else (
            "It can no longer be cancelled by you, because the food is already made.")  # fmt: skip
        return _join(where, can)
    if topic == "items":
        return _join(f"You ordered {', '.join(tools.run('get_order_status')['items'])}.", where, _when(tools))
    if topic == "delivered" and status != "DELIVERED":
        return _join("No, it has not been delivered." if status == "CANCELLED" else "No, not yet.", where, _when(tools), _worry(tools))
    if topic == "late" and status == "DELIVERED":
        return _lateness(tools)
    if topic == "late":
        return _join(where, _when(tools), _lateness(tools) or _on_time(tools))
    if topic == "finding_rider":
        story = _finding_rider(tools)
        already_said = status == "READY" and not tools.run("get_order_status")["rider_assigned"]
        return _join(story, "" if already_said else where, _when(tools), "" if already_said else _worry(tools))
    if topic == "when" and _when(tools):
        return _join(_when(tools), where, _worry(tools))
    if topic == "rider" and status in ("PLACED", "ACCEPTED"):
        return _join("There is no rider yet, because the food is not ready.", where, _when(tools))
    if status == "DELIVERED":
        return "Yes, your order has been delivered. Enjoy your meal!" if topic == "delivered" else "Your order has been delivered. Enjoy your meal!"
    return _join(where, _when(tools), _worry(tools))


def _worry(tools: SupportTools) -> str:
    """Nobody asked, but a late order is worth saying so."""
    eta = tools.run("get_eta")
    return _lateness(tools) if eta["status"] != "DELIVERED" and (eta["is_late"] or eta["at_risk_of_being_late"]) else ""
