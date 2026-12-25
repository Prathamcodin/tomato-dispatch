"""Plain answers built only from the tool data, for when no AI provider is available or its answer fails a check.

Two steps: what does the question ask about (understand.py), then a sentence for each of those topics, followed by where the
order stands. "Can I cancel and get my money back?" asks two things, so it gets two answers. This file decides what is
said; the sentences themselves are in words.py, in English, Hindi and Hinglish, and the answer comes in the language of the
question.
"""

from app.support.tools import SupportTools
from app.support.topics import MONEY, about_fees, about_more_money, yes_or_no
from app.support.understand import Reading, by_rules
from app.support.words import Voice, language_of


def _join(*sentences: str) -> str:
    return " ".join(sentence for sentence in sentences if sentence)


# ---------- the facts, one sentence each ----------


def _where(tools: SupportTools, say: Voice) -> str:
    """Where the order stands."""
    order = tools.run("get_order_status")
    status, restaurant = order["status"], order["restaurant"]
    if status == "PLACED":
        what = {"PAID": "waiting_for_restaurant", "UNDERPAID": "underpaid", "FAILED": "payment_failed"}
        return say(what.get(order["payment_status"], "waiting_for_payment"), restaurant=restaurant)
    if status == "ACCEPTED":
        return say("cooking", restaurant=restaurant)
    if status == "DELIVERED":
        return say("delivered", time=say.how_long(order["seconds_since_delivery"]))
    if status == "CANCELLED":
        return say("cancelled_because", reason=order["cancel_reason"]) if order["cancel_reason"] else say("cancelled")
    if status == "READY" and not order["rider_assigned"]:
        return say("finding_a_rider", restaurant=restaurant)
    return _rider(tools, say)


def _rider(tools: SupportTools, say: Voice) -> str:
    """Where the rider of a READY or PICKED_UP order is."""
    order, rider = tools.run("get_order_status"), tools.run("get_rider_location")
    known = rider.get("location_known")
    if order["status"] == "READY":
        sentence, km = "to_the_restaurant", rider.get("km_to_restaurant")
    else:
        sentence, km = "to_you", rider.get("km_to_customer")
    if not known:
        return _join(say(sentence, restaurant=order["restaurant"]), say("no_location"))
    text = say(f"{sentence}_km", restaurant=order["restaurant"], km=f"{km:.1f}")
    silent = 0 if rider["online"] else rider["seconds_since_last_update"] or 0
    return _join(text, "" if rider["online"] else say("last_location", time=say.minutes(int(silent // 60))))


def _when(tools: SupportTools, say: Voice) -> str:
    eta = tools.run("get_eta")
    if eta["eta_minutes"] is None or eta["status"] in ("PLACED", "DELIVERED", "CANCELLED"):
        return ""
    return say("arrives", within=say.within(eta["eta_minutes"]))


def _lateness(tools: SupportTools, say: Voice) -> str:
    """Is it late, and why? Empty for an order that is on time and has nothing slowing it down."""
    delay = tools.run("get_delay_analysis")
    status, time = delay["status"], say.minutes(delay["minutes_late"])
    if status == "CANCELLED":
        return ""
    if status == "DELIVERED" and not delay["is_late"]:
        return say("was_in_time")
    text = ""
    if delay["is_late"]:
        text = say("was_late" if status == "DELIVERED" else "is_late", time=time)
    elif delay["at_risk_of_being_late"]:
        text = say("may_be_late")
    return _join(text, say("main_reason", reason=say.reason(delay["reasons"][0])) if delay["reasons"] else "")


def _on_time(tools: SupportTools, say: Voice) -> str:
    eta = tools.run("get_eta")
    if eta["status"] == "PLACED":
        return say("only_waiting_for_that")
    if eta["promised_in_minutes"] and not eta["at_risk_of_being_late"]:
        return say("not_late", within=say.within(eta["promised_in_minutes"]))
    return ""


def _finding_rider(tools: SupportTools, say: Voice) -> str:
    """How the search for a rider is going, or went."""
    search = tools.run("get_dispatch_history")
    status, restaurant = search["status"], tools.run("get_order_status")["restaurant"]
    if status in ("PLACED", "ACCEPTED"):
        return say("no_search_yet")
    others = [say(what, n=n) for what, n in (("did_not_answer", search["offers_timed_out"]), ("declined", search["offers_declined"])) if n]
    unanswered = say("and", one=others[0], other=others[1]) if len(others) == 2 else "".join(others)
    if search["rider_assigned"]:
        return say("accepted_after", others=unanswered) if unanswered else say("accepted")
    if status != "READY":
        return ""
    if search["waiting_for_an_answer"]:
        now = "asking"
    elif search["offers_made"]:
        now = "asking_the_next"
    else:
        now = "nobody_free" if search["found_nobody_free_in_range"] else "looking"
    waited = say("nobody_accepted", restaurant=restaurant, time=say.minutes(search["minutes_since_ready"] or 0))
    return _join(waited, say("so_far", others=unanswered) if unanswered else "", say(now))


def _payment(question: str, tools: SupportTools, say: Voice) -> list[str]:
    order = tools.run("get_order_status")
    what = {"PAID": "paid", "UNDERPAID": "paid_too_little", "FAILED": "not_paid", "REFUND_DUE": "was_paid"}
    return [
        say(what.get(order["payment_status"], "to_be_paid"), total=say.money(order["total"], order["currency"])),
        say("only_the_items") if about_fees(question) else "",
        say("nothing_more_to_pay") if about_more_money(question) and order["payment_status"] == "PAID" else "",
        _owed(tools, say),
    ]


def _owed(tools: SupportTools, say: Voice) -> str:
    order = tools.run("get_order_status")
    return say("owed", amount=say.money(order["refund_due"], order["currency"])) if order["refund_due"] else ""


def _cancel(tools: SupportTools, say: Voice) -> list[str]:
    order = tools.run("get_order_status")
    if order["status"] == "CANCELLED":
        return [_owed(tools, say)]
    if not order["customer_can_cancel"]:
        return [say("cannot_cancel" if order["status"] == "DELIVERED" else "food_is_made")]
    return [say("can_cancel"), say("money_back", amount=say.money(order["amount_paid"], order["currency"])) if order["amount_paid"] else ""]


def _refund(tools: SupportTools, say: Voice) -> list[str]:
    order = tools.run("get_order_status")
    if not order["amount_paid"]:
        return [say("nothing_paid")]
    owed = [_owed(tools, say), say("payout_day")] if order["refund_due"] else []
    if order["customer_can_cancel"]:  # that is how the money comes back
        return [*owed, *_cancel(tools, say)]
    return owed or [say("no_refund")]


# ---------- the answer ----------


def _about(topic: str, question: str, tools: SupportTools, say: Voice, alone: bool) -> list[str]:
    """What there is to say on this topic (alone: the question is about nothing else). Where the order is and when it comes follow once, for all of them."""
    order = tools.run("get_order_status")
    status = order["status"]
    if topic == "someone_else":
        return [say("only_this_order")]
    if topic == "thanks":
        return [say("welcome")]
    if topic == "other":
        return [say("only_orders")]
    if topic == "refund":
        return _refund(tools, say)
    if topic == "cancel":
        return _cancel(tools, say)
    if topic == "payment":
        return _payment(question, tools, say)
    if topic == "change":
        return [say("cannot_change"), *_cancel(tools, say)]
    if topic == "human":
        return [say("no_person")]
    if topic == "bad_rider":
        return [say("sorry"), say("rider_trouble"), *(_payment(question, tools, say) if about_more_money(question) else [])]
    if topic == "items":
        return [say("items", items=", ".join(order["items"]))]
    if topic in ("delivered", "missing") and status != "DELIVERED":
        return [say("not_yet" if alone and status != "CANCELLED" and yes_or_no(question) else "not_delivered")]
    if topic == "finding_rider":
        return [_finding_rider(tools, say)]
    if topic in ("rider", "contact_rider") and status in ("PLACED", "ACCEPTED"):
        return [say("no_rider_yet")]
    if topic == "contact_rider" and order["rider_assigned"]:
        return [say("no_contact")]
    return []


def _apology(topics: tuple[str, ...], tools: SupportTools, say: Voice) -> str:
    """The order counts as delivered, and the customer says it never came or something was wrong with it. We say what we
    know and what we cannot do. We do not argue, and we do not wish them a good meal."""
    if "missing" in topics:
        ago = say.how_long(tools.run("get_order_status")["seconds_since_delivery"])
        return _join(say("sorry"), say("records", time=ago), say("still_missing"), _owed(tools, say))
    if "complaint" in topics:
        late = _lateness(tools, say) if "late" in topics and tools.run("get_delay_analysis")["is_late"] else ""
        return _join(say("sorry"), late, say("wrong_food"), _owed(tools, say))
    return ""


def answer(question: str, tools: SupportTools, say: Voice | None = None, reading: Reading | None = None) -> str:
    say = say or Voice(language_of(question))
    reading = reading or by_rules(question)
    topics, declined = ("someone_else",) if tools.names_another_order(question) else reading.topics, reading.declined
    order = tools.run("get_order_status")
    status, where, when = order["status"], _where(tools, say), _when(tools, say)
    if status == "DELIVERED":
        if apology := _apology(topics, tools, say):
            return apology
        if "delivered" in topics and yes_or_no(question):
            where = say("yes_delivered", time=say.how_long(order["seconds_since_delivery"]))
        if {"where", "when", "delivered", "rider"} & set(topics):
            where = _join(where, say("somebody_took_it_in"))
    if topics == ("when",) and when and not declined:
        return _join(when, where, _worry(tools, say))

    said = [sentence for topic in topics for sentence in _about(topic, question, tools, say, len(topics) == 1)]
    if declined and status not in ("DELIVERED", "CANCELLED"):
        said.insert(0, say("we_change_nothing"))
    if "cancel" in declined and status == "CANCELLED":  # "I never cancelled it!"
        said.append(_owed(tools, say))
    if topics[0] == "complaint":  # the food may be there already, although nobody has told us that it was delivered
        said = [say("sorry"), say("food_trouble"), *said] if status in ("READY", "PICKED_UP") else [say("not_delivered"), *said]
    searching = "finding_rider" in topics and status == "READY" and not order["rider_assigned"]  # that story says where it is
    unpaid = status == "PLACED" and ("payment" in topics or ("refund" in topics and not order["amount_paid"]))  # said already, too
    only_money = set(topics) <= set(MONEY)
    if not searching and not (unpaid and only_money):
        said.append(where)
    if not only_money:
        said.append(when)
    if "late" in topics:
        said.append(_lateness(tools, say) or _on_time(tools, say))
    elif not only_money and not searching:
        said.append(_worry(tools, say))
    return _join(*dict.fromkeys(said))


def _worry(tools: SupportTools, say: Voice) -> str:
    """Nobody asked, but a late order is worth saying so."""
    eta = tools.run("get_eta")
    return _lateness(tools, say) if eta["status"] != "DELIVERED" and (eta["is_late"] or eta["at_risk_of_being_late"]) else ""
