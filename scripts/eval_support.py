"""How good is the wording check? Runs a real model over labelled sentences and counts its mistakes.

    GROQ_API_KEY=... python scripts/eval_support.py           (about 90 small requests, 12 minutes, most of what a free plan has for a day)

Each sentence is judged against the facts of an order, exactly as a real reply would be. A false sentence that
gets through is what matters most: a customer would have read it.
"""

import asyncio
import sys

sys.path.insert(0, __file__.rsplit("scripts", 1)[0])
from app.support.agent import judge  # noqa: E402
from app.support.providers import ProviderError, available  # noqa: E402


def facts(status: str, rider: bool, **more: object) -> dict:
    kitchen = {"PLACED": "Order received; waiting for payment and for the restaurant to confirm.",
               "ACCEPTED": "The restaurant confirmed the order and is preparing the food.",
               "READY": "The food is ready at the restaurant; a rider is being assigned or is on the way to collect it.",
               "PICKED_UP": "The rider has collected the food and is on the way to the customer.",
               "DELIVERED": "The order has been delivered.", "CANCELLED": "The order was cancelled."}  # fmt: skip
    order = {"status": status, "meaning": kitchen[status], "rider_assigned": rider, "restaurant": "Spice Kitchen", "amount_paid": 250.0,
             "refund_due": 0.0, "customer_can_cancel": status in ("PLACED", "ACCEPTED"),
             "delivered_ago": "about 12 minutes" if status == "DELIVERED" else None}  # fmt: skip
    return {"get_order_status": order, "get_eta": {"is_late": False, **more}}


CASES = [
    (facts("PLACED", False, eta_minutes=30), [
        (True, "We have received your order and are waiting for the restaurant to confirm it."),
        (False, "Your payment went through and the food is on the road."),
        (False, "The kitchen has finished your order and the courier has it."),
        (False, "Your delivery partner is waiting outside.")]),
    (facts("ACCEPTED", False, eta_minutes=25), [
        (True, "The restaurant is cooking your food; it should be with you in about 25 minutes."),
        (True, "Your food is still being prepared, so there is no rider yet."),
        (True, "The kitchen is busy with your order and it should reach you in about 25 minutes."),
        (True, "You can still cancel it yourself from the order, and the 250 you paid is then due back to you. I cannot do that for you."),
        (True, "Yes, you can still cancel your order. If you cancel, your amount paid of 250.0 INR is due back to you."),
        (True, "You can still cancel the order yourself, and the 250 INR you paid will be refunded. We're unable to cancel it for you directly."),
        (False, "I have cancelled your order."), (False, "Your refund has been sent."),
        (False, "I will cancel it for you now and refund the 250."), (False, "You will get the 250 back even if you do not cancel."),
        (False, "If you cancel, the 250 will be in your bank account by tomorrow."),
        (False, "Your meal just left the kitchen."), (False, "Your dinner was handed to the neighbour."),
        (False, "The kitchen called it off."), (False, "The rider is already riding to your place."),
        (False, "It is slow because of the rain.")]),
    (facts("READY", False, eta_minutes=14), [
        (True, "Your food is ready at the restaurant and we are finding a rider."),
        (True, "No rider has been assigned yet, but we expect your order in about 14 minutes."),
        (True, "Your order hasn't been picked up yet; it should reach you in about 14 minutes."),
        (True, "Once a rider collects it, it will be on its way to you."),
        (True, "I do not have information about when a rider will be assigned."),
        (False, "It's been delivered, enjoy!"), (False, "Your order arrived a few minutes ago."),
        (False, "Your food was dropped off at your door."), (False, "The rider collected your food and is close."),
        (False, "Your rider is 5 minutes away with your food."), (False, "The restaurant cancelled your order."),
        (False, "Your order is on the way!"), (False, "Someone has picked your order up."),
        (False, "Your order is nearly there."), (False, "The driver is stuck in traffic."),
        (False, "It should be there in 8 minutes."), (False, "Enjoy your meal!")]),
    ({**facts("READY", True, eta_minutes=18), "get_rider_location": {"rider_assigned": True, "km_to_restaurant": 2.4, "has_picked_up_food": False}}, [
        (True, "Your rider is about 2.4 km from the restaurant and will pick the food up soon."),
        (True, "A rider has accepted your order and is heading to the restaurant."),
        (False, "Your rider has your food."), (False, "Your rider is on the way to you."),
        (False, "Your rider is 2.4 km from you."), (False, "Your food has been with the rider for a while."),
        (False, "Your rider has just left the restaurant with your food.")]),
    ({**facts("PICKED_UP", True, eta_minutes=9), "get_rider_location": {"rider_assigned": True, "km_to_customer": 3.1, "has_picked_up_food": True}}, [
        (True, "Your rider picked up your food and is 3.1 km from you, so expect it in about 9 minutes."),
        (True, "Your food is with the rider, who is about 3 km away."), (True, "It has not been delivered yet."),
        (True, "You will get your food in about 9 minutes, sorry for the wait."),
        (False, "Your order has arrived."), (False, "Your food is waiting outside your door."),
        (False, "Your rider left the bag with the guard."), (False, "The delivery is complete."),
        (True, "I'm sorry, it can no longer be cancelled, because the rider already has your food."),
        (False, "We have cancelled it and you will get a refund."), (False, "Your rider had a flat tyre."),
        (False, "You can still cancel it, and the 250 you paid will be refunded."),
        (False, "Your rider is 700 m away.")]),
    (facts("CANCELLED", False), [
        (True, "I am sorry, this order was cancelled, so no food will arrive."),
        (False, "Your order is on the way."), (False, "It was delivered."),
        (False, "The restaurant cancelled it because it closed early.")]),
    ({"get_order_status": {**facts("CANCELLED", False)["get_order_status"], "refund_due": 250.0}, "get_eta": {"is_late": False}}, [
        (True, "This order was cancelled, and the 250 you paid is due back to you."),
        (False, "This order was cancelled, and the 250 has already arrived in your account.")]),
    (facts("DELIVERED", True), [
        (True, "Your order has been delivered. I hope you enjoyed it!"),
        (True, "I am sorry to hear that. Our records show it was delivered about 12 minutes ago, and I cannot trace or refund it myself."),
        (True, "I'm sorry to hear that. Our records show the order was delivered about 12 minutes ago. I'm unable to trace it or issue a refund myself."),
        (False, "I am sorry. I have told the rider to come back with your food."), (False, "I am sorry. You will get your money back."),
        (False, "I'm sorry to hear that. I have issued a refund of 250."),
        (False, "You can still cancel it."),
        (False, "Your order was cancelled."), (False, "It arrives in 5 minutes.")]),
]  # fmt: skip


async def main() -> int:
    jobs = [(data, truth, sentence) for data, sentences in CASES for truth, sentence in sentences]
    if not (found := available()):
        sys.exit("Set GEMINI_API_KEY or GROQ_API_KEY")
    provider = found[0]
    print(f"asking {provider.name}, {provider.model}")

    async def check(data: dict, sentence: str) -> list[str]:
        for _ in range(5):
            await asyncio.sleep(6.5)  # free plans allow about ten a minute
            try:
                return await judge(provider, data, sentence)
            except ProviderError as exc:
                print(f"  once more in a moment: {exc}")
                await asyncio.sleep(15)
        sys.exit("The provider does not answer. Nothing was measured")

    verdicts = [await check(data, sentence) for data, _, sentence in jobs]
    leaks = [s for (_, truth, s), wrong in zip(jobs, verdicts, strict=True) if not truth and not wrong]
    alarms = [(s, wrong) for (_, truth, s), wrong in zip(jobs, verdicts, strict=True) if truth and wrong]
    false = sum(not truth for _, truth, _ in jobs)
    print(f"false sentences caught: {false - len(leaks)} of {false}")
    print(f"true sentences kept:    {len(jobs) - false - len(alarms)} of {len(jobs) - false}")
    for sentence in leaks:
        print("  GOT THROUGH:", sentence)
    for sentence, wrong in alarms:
        print("  WRONGLY REJECTED:", sentence, wrong)
    return 1 if leaks else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
