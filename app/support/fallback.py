"""Plain answers built only from the tool data, for when Claude is unavailable or its answer fails a check.

Two steps: what does the question ask about (topics_of), then a sentence for each of those topics, followed by where the
order stands. "Can I cancel and get my money back?" asks two things, so it gets two answers. The words of the question
only choose which facts are told. They never become facts: "my order was delivered, right?" gets "No, not yet" as long as
the database says so.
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
        ("refund", r"\b(refund\w*|money back|return my money|pais[ae] wapas|reimburse\w*|compensat\w*)\b"),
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


# Where one question ends and the next begins. Each part is looked at by itself.
PARTS = re.compile(r"[,;.!?\n]+|\b(?:and|but|or|also|because|aur|lekin)\b", re.I)
MONEY = ("refund", "cancel", "payment")  # asked in one breath, so all of them count and not only the first


def _topics_in(part: str) -> list[str]:
    if re.search(r"\b(kitni der|how long (will|until|till|before|does|is it going))\b", part, re.I) and not re.search(r"\b(why|late)\b", part, re.I):
        return ["when"]
    found = [topic for topic, pattern in TOPICS if pattern.search(part)]
    return [topic for topic in found if topic in MONEY] if found and found[0] in MONEY else found[:1]


def topics_of(question: str) -> list[str]:
    """Everything the question asks about, the main topic first."""
    question = question.replace("’", "'")  # what phones type
    found = [topic for part in (question, *PARTS.split(question)) for topic in _topics_in(part)]
    return list(dict.fromkeys(topic for topic in found if topic != "thanks")) or found[:1] or ["other"]


# What somebody says who has a problem with an order that counts as delivered.
_NOT = r"(never|not|nothing|nobody|no ?one|no (food|order|meal|parcel|delivery)|(did|has|have|had|was|is)n'?t)"
MISSING = re.compile(
    rf"\b{_NOT}\b(\W+\w+){{0,2}}?\W+(receiv\w*|arriv\w*|c[ao]me|g[eo]t|gotten|deliver\w*|reach\w*|here)\b"
    r"|\b(got|received) nothing\b|\bcan('?t| ?not) find (it|my|the)\b|\bdo(n'?t| not) have (it|my (food|order|meal))\b"
    r"|\b(order|food|meal|parcel) (is|was|went|has gone) missing\W*$|\bmissing (order|food|meal|parcel)\b|\bst[eo]len?\b"
    r"|\bwrong (address|house|door|flat|place|person)\b|\bsome(one|body) else (got|took|has|received|ate)\b"
    r"|\bnahi+n? (mil\w*|aa?y\w*|pahunch\w*)|\b(mil[aie]|aa?y[aie]|pahunch\w*) nahi+n?\b",
    re.I,
)
ONLY_MONEY = re.compile(r"\b(refund|money|pais[ae])\b(?!.*\b(food|order|meal|khana)\b)", re.I)  # "my refund never came"
COMPLAINT = re.compile(
    r"\b(cold|stale|raw|undercooked|burnt|burned|spill\w*|spilt|leak\w*|soggy|rotten|disgusting|horrible|terrible|awful|bad|worst|broken|damaged|"
    r"wrong|incorrect|incomplete|missing|not what i|hair|insects?|sick|poison\w*|complain\w*|thand[ai]|kharab|galat)\b",
    re.I,
)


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
        return f"Your order was delivered {order['delivered_ago']} ago."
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
            return "It arrived within the time we promised."
        text = f"It was delivered {_minutes(late)} later than we promised, and we are sorry about that."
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


def _owed(tools: SupportTools) -> str:
    order = tools.run("get_order_status")
    return f"{order['refund_due']:.2f} {order['currency']} is marked as due back to you for this order." if order["refund_due"] else ""


def _cancel(tools: SupportTools) -> list[str]:
    order = tools.run("get_order_status")
    if order["status"] == "CANCELLED":
        return [_owed(tools)]
    if not order["customer_can_cancel"]:
        return ["It can no longer be cancelled" + ("." if order["status"] == "DELIVERED" else " by you, because the food is already made.")]
    money = f"If you do, the {order['amount_paid']:.2f} {order['currency']} you paid is due back to you." if order["amount_paid"] else ""
    return ["You can still cancel it from the order itself; I cannot do that here.", money]


def _refund(tools: SupportTools) -> list[str]:
    order = tools.run("get_order_status")
    if not order["amount_paid"]:
        return ["We have not received a payment for this order, so there is nothing to pay back."]
    if order["customer_can_cancel"]:  # that is how the money comes back
        return [_owed(tools), *_cancel(tools)]
    return [_owed(tools) or "There is no refund due on this order."]


# ---------- the answer ----------


def _about(topic: str, tools: SupportTools, alone: bool) -> list[str]:
    """What there is to say on this topic (alone: the question is about nothing else). Where the order is and when it comes follow once, for all of them."""
    order = tools.run("get_order_status")
    status = order["status"]
    if topic == "someone_else":
        return ["I can only talk about this one order, not about anybody else's."]
    if topic == "thanks":
        return ["Happy to help!"]
    if topic == "other":
        return ["I can only help with this order's status and delivery."]
    if topic == "refund":
        return _refund(tools)
    if topic == "cancel":
        return _cancel(tools)
    if topic == "payment":
        return [_payment(tools), _owed(tools)]
    if topic == "items":
        return [f"You ordered {', '.join(order['items'])}."]
    if topic == "delivered" and status != "DELIVERED":
        return ["No, not yet." if alone and status != "CANCELLED" else "It has not been delivered."]
    if topic == "finding_rider":
        return [_finding_rider(tools)]
    if topic == "rider" and status in ("PLACED", "ACCEPTED"):
        return ["There is no rider yet, because the food is not ready."]
    return []


def _apology(question: str, topics: list[str], tools: SupportTools) -> str:
    """The order counts as delivered, and the customer says it never came or something was wrong with it. We say what we
    know and what we cannot do. We do not argue, and we do not wish them a good meal."""
    question = question.replace("’", "'")
    person = "that needs a person from our team."
    if any(MISSING.search(part) and not ONLY_MONEY.search(part) for part in PARTS.split(question)):
        ago = tools.run("get_order_status")["delivered_ago"]
        return _join("I am sorry to hear that.", f"Our records show it was delivered {ago} ago, so please check whether somebody took it in for you.",
                     f"If it is still missing, I cannot trace it or refund it from here: {person}", _owed(tools))  # fmt: skip
    if COMPLAINT.search(question):
        late = _lateness(tools) if "late" in topics and tools.run("get_delay_analysis")["is_late"] else ""
        return _join("I am sorry to hear that.", late, "I can see when an order was delivered but not what was in the bag, so I cannot put this "
                     f"right or refund it from here: {person}", _owed(tools))  # fmt: skip
    return ""


def answer(question: str, tools: SupportTools) -> str:
    topics = ["someone_else"] if tools.names_another_order(question) else topics_of(question)
    order = tools.run("get_order_status")
    status, where, when = order["status"], _where(tools), _when(tools)
    if status == "DELIVERED":
        if apology := _apology(question, topics, tools):
            return apology
        if "delivered" in topics:
            where = f"Yes, {_inline(where)}"
        if {"where", "when", "delivered", "rider"} & set(topics):
            where += " If it is not with you, please check whether somebody took it in for you."
    if topics == ["when"] and when:
        return _join(when, where, _worry(tools))

    said = [sentence for topic in topics for sentence in _about(topic, tools, len(topics) == 1)]
    searching = "finding_rider" in topics and status == "READY" and not order["rider_assigned"]  # that story says where it is
    unpaid = status == "PLACED" and ("payment" in topics or ("refund" in topics and not order["amount_paid"]))  # said already, too
    only_money = set(topics) <= set(MONEY)
    if not searching and not (unpaid and only_money):
        said.append(where)
    if not only_money:
        said.append(when)
    if "late" in topics:
        said.append(_lateness(tools) or _on_time(tools))
    elif not only_money and not searching:
        said.append(_worry(tools))
    return _join(*dict.fromkeys(said))


def _worry(tools: SupportTools) -> str:
    """Nobody asked, but a late order is worth saying so."""
    eta = tools.run("get_eta")
    return _lateness(tools) if eta["status"] != "DELIVERED" and (eta["is_late"] or eta["at_risk_of_being_late"]) else ""
