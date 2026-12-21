"""Plain answers built only from the tool data, for when Claude is unavailable or its answer fails a check."""

import re

from app.support.tools import SupportTools

LATE_WORDS = re.compile(r"\b(late|delay|delayed|slow|long|taking|why|still|stuck|waiting)\b", re.I)


def _when(minutes: int | None) -> str:
    if minutes is None:
        return ""
    if minutes <= 1:
        return "in about a minute"
    return f"in about {minutes} minutes"


def _inline(sentence: str) -> str:
    """Lower-case the first letter to use it inside a sentence, but leave "GPS" alone."""
    return sentence if sentence[:2].isupper() else sentence[:1].lower() + sentence[1:]


def answer(question: str, tools: SupportTools) -> str:
    status_info = tools.run("get_order_status")
    rider = tools.run("get_rider_location")
    eta = tools.run("get_eta")
    status = status_info["status"]
    restaurant = status_info["restaurant"]
    when = _when(eta.get("eta_minutes"))
    wants_reason = bool(LATE_WORDS.search(question))

    if status == "PLACED":
        if status_info["payment_status"] == "PAID":
            text = f"Your payment went through and we are waiting for {restaurant} to confirm the order."
        elif status_info["payment_status"] == "UNDERPAID":
            text = "We have your order, but the payment did not cover the total, so the restaurant has not started it yet."
        elif status_info["payment_status"] == "FAILED":
            text = "We have your order, but the payment did not go through, so the restaurant has not started it yet."
        else:
            text = "We have your order and are waiting for the payment to be confirmed. The restaurant starts cooking once it is."
    elif status == "ACCEPTED":
        text = f"{restaurant} is preparing your food. It should reach you {when}."
    elif status == "READY" and not rider.get("rider_assigned"):
        text = f"Your food is ready at {restaurant} and we are assigning a rider to collect it. Expected delivery is {when}."
    elif status == "READY":
        distance = rider.get("km_to_restaurant")
        where = f", about {distance:.1f} km away from it" if isinstance(distance, (int, float)) else ""
        text = f"Your food is ready and your rider is on the way to {restaurant}{where}. Expected delivery is {when}."
    elif status == "PICKED_UP":
        distance = rider.get("km_to_customer")
        where = f" and is about {distance:.1f} km from you" if isinstance(distance, (int, float)) else ""
        text = f"Your rider has your food{where}. It should reach you {when}."
    elif status == "DELIVERED":
        text = "Your order has been delivered. Enjoy your meal!"
    else:
        reason = status_info.get("cancel_reason")
        text = "This order was cancelled" + (f" ({reason})." if reason else ".")

    if status in ("DELIVERED", "CANCELLED") or not (wants_reason or eta["is_late"] or eta["at_risk_of_being_late"]):
        return text
    delay = tools.run("get_delay_analysis")
    if delay["minutes_late"]:
        text += f" It is running about {delay['minutes_late']} minutes late."
    if delay["reasons"]:
        main = delay["reasons"][0]
        text += f" Main reason: {_inline(main['reason'])} ({_inline(main['evidence'])})."
    elif status == "PLACED":
        text += " That is the only thing it is waiting for."
    elif eta["promised_in_minutes"] and not eta["at_risk_of_being_late"]:
        text += f" It is not late: we promised it in about {eta['promised_in_minutes']} minutes."
    return text
