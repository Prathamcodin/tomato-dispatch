"""The three bonus features, shown one by one against a running server (test mode). Takes about 15 seconds.

    python scripts/demo_bonus.py --base-url http://localhost:8000

A  Batching        a second order on the same route goes to the rider who already has one; one the other way does not
B  Surge           a rider 10 km away is out of range, until there are more orders than free riders
C  Rate limiting   one customer floods support and gets 429; another customer is not affected

Every run makes its own riders, restaurants and customers, so it can be repeated at any time. Exit code 1 if a
scenario did not go as described.
"""

import argparse
import asyncio
import hashlib
import hmac
import json
import sys
import time
import uuid
from collections import Counter

import httpx

NEAR = {"lat": 12.9716, "lng": 77.5946}
KM = 1 / 111.2  # one kilometre north, in degrees
failed: list[str] = []


def show(ok: bool, text: str) -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {text}")
    if not ok:
        failed.append(text)


class Demo:
    def __init__(self, client: httpx.AsyncClient, secret: str) -> None:
        self.c, self.secret = client, secret
        self.placed: list[tuple[str, dict]] = []  # every order, with its restaurant

    async def ask(self, method: str, url: str, who: dict | None = None, status: int = 200, **kw: object) -> dict:
        headers = {**({"Authorization": f"Bearer {who['token']}"} if who else {}), **kw.pop("headers", {})}
        r = await self.c.request(method, url, headers=headers, **kw)
        if r.status_code != status:
            sys.exit(f"{method} {url} answered {r.status_code}, not {status}: {r.text[:300]}")
        return r.json()

    async def actors(self, riders: int, customers: int = 1) -> dict:
        body = {"riders": riders, "restaurants": 1, "customers": customers, "near": NEAR, "rider_capacity": 2, "details": True}
        return await self.ask("POST", "/api/eval/actors", json=body)

    async def ping(self, rider: dict, north_km: float) -> None:
        here = {"lat": NEAR["lat"] + north_km * KM, "lng": NEAR["lng"]}
        await self.ask("POST", f"/api/riders/{rider['id']}/location", rider, json=here)

    async def ready_order(self, a: dict, north_km: float) -> str:
        """Ordered, paid and cooked; goes `north_km` north of the restaurant (negative: south)."""
        restaurant, customer = a["restaurants"][0], a["customers"][0]
        body = {"restaurant_id": restaurant["id"], "items": [{"name": "Thali", "price": 150, "quantity": 1}],
                "delivery": {"lat": NEAR["lat"] + north_km * KM, "lng": NEAR["lng"]}}  # fmt: skip
        order = await self.ask("POST", "/api/orders", customer, 201, json=body, headers={"Idempotency-Key": str(uuid.uuid4())})
        self.placed.append((order["id"], restaurant))
        paid = {"id": f"evt_{uuid.uuid4().hex}", "type": "payment.succeeded", "data": {"order_id": order["id"], "amount": order["total"]}}
        raw, t = json.dumps(paid).encode(), int(time.time())
        signature = hmac.new(self.secret.encode(), f"{t}.".encode() + raw, hashlib.sha256).hexdigest()
        await self.ask("POST", "/api/payments/webhook", content=raw, headers={"X-Signature": f"t={t},v1={signature}"})
        await self.ask("POST", f"/api/orders/{order['id']}/status", restaurant, json={"status": "READY"})
        return order["id"]

    async def offer(self, riders: list[dict], order_ids: list[str], within: float) -> tuple[dict, dict] | None:
        """The first offer any of these riders gets for one of these orders."""
        until = time.monotonic() + within
        while time.monotonic() < until:
            for rider in riders:
                for offer in (await self.ask("GET", f"/api/riders/{rider['id']}/offers", rider))["offers"]:
                    if offer["order_id"] in order_ids:
                        return rider, offer
            await asyncio.sleep(0.25)
        return None

    async def accept(self, rider: dict, offer: dict) -> None:
        await self.ask("POST", f"/api/riders/{rider['id']}/offers/{offer['offer_id']}/accept", rider)

    async def surge_at(self, a: dict, order_id: str) -> dict:
        """What the dispatcher counted when it last looked for a rider for this order."""
        events = (await self.ask("GET", f"/api/orders/{order_id}/events", a["customers"][0]))["events"]
        seen = [e["data"]["surge"] for e in events if "surge" in e["data"]]
        return seen[-1] if seen else {}

    @staticmethod
    def told(surge: dict) -> str:
        return f"{surge.get('level')} ({surge.get('demand')} waiting, {surge.get('supply')} free riders nearby)"

    async def clean_up(self) -> None:
        """Nobody is going to deliver these: cancel them, so that they do not wait for the riders of whoever is next."""
        for order_id, restaurant in self.placed:
            await self.ask("POST", f"/api/orders/{order_id}/status", restaurant, json={"status": "CANCELLED"})

    # ---------- the scenarios ----------

    async def batching(self) -> None:
        for second_km, story in ((3.3, "goes the same way (3.3 km north)"), (-3.3, "goes the other way (3.3 km south)")):
            a = await self.actors(riders=2)
            busy, idle = a["riders"]
            await self.ping(busy, 0)
            await self.ping(idle, 1.5)
            first = await self.offer([busy, idle], [await self.ready_order(a, 3.0)], 10)
            if first is None or first[0] is not busy:
                return show(False, "the first order goes to the rider at the restaurant")
            await self.accept(*first)
            second = await self.offer([busy, idle], [await self.ready_order(a, second_km)], 10)
            print(f"  Rider A is at the restaurant with an order going 3 km north, rider B is free, 1.5 km away. A second order {story}.")
            if second is None:
                show(False, "the second order is offered to somebody")
            elif second_km > 0:
                show(second[0] is busy and second[1]["batched"], "it goes to rider A, marked as batched: one trip for both")
            else:
                show(second[0] is idle and not second[1]["batched"], "it goes to rider B: with A it would arrive after a long detour")

    async def surge(self) -> None:
        a = await self.actors(riders=1)
        rider = a["riders"][0]
        await self.ping(rider, 10)
        orders = [await self.ready_order(a, 2.0)]
        nobody = await self.offer([rider], orders, 4)
        print(f"  One order, and one rider 10 km away. Dispatcher: {self.told(await self.surge_at(a, orders[0]))}")
        show(nobody is None, "no offer: riders are searched up to 8 km away")
        await self.ping(rider, 10)
        orders += [await self.ready_order(a, 2.0) for _ in range(2)]
        found = await self.offer([rider], orders, 15)
        if found is None:
            return show(False, "with three orders waiting the search reaches the rider")
        print(f"  Two more orders, same rider. Dispatcher: {self.told(await self.surge_at(a, found[1]['order_id']))}")
        show(found[1]["distance_km"] > 8, f"surge: the search now reaches 12 km, and the rider {found[1]['distance_km']:.1f} km away is asked")

    async def rate_limiting(self) -> None:
        a = await self.actors(riders=1, customers=2)
        loud, quiet = a["customers"]
        a["customers"] = [quiet]
        await self.ready_order(a, 1.0)
        # The loud customer has no order, so the questions that get through cost no AI call: they answer 404.
        ask = {"url": "/api/support/ask", "json": {"question": "Where is my order?"}}
        many = await asyncio.gather(*(self.c.post(**ask, headers={"Authorization": f"Bearer {loud['token']}"}) for _ in range(80)))
        codes = Counter(r.status_code for r in many)
        refused = [r for r in many if r.status_code == 429]
        print(f"  One customer asks support 80 times at once (60 are allowed, then one a second). Answers: {dict(codes)}")
        show(0 < len(refused) <= 20 and codes[404] >= 60, "the questions above the limit get 429")
        show(bool(refused) and all(int(r.headers["Retry-After"]) >= 1 for r in refused), "with a Retry-After header saying when to try again")
        other = await self.c.post(**ask, headers={"Authorization": f"Bearer {quiet['token']}"})
        show(other.status_code == 200, f"another customer is answered as usual: {other.json().get('answer', other.text)!r}")


async def main(base: str, secret: str) -> int:
    async with httpx.AsyncClient(base_url=base, timeout=60) as client:
        demo = Demo(client, secret)
        scenarios = (("A  Batching", demo.batching), ("B  Surge-aware assignment", demo.surge), ("C  Rate limiting", demo.rate_limiting))
        try:
            for title, scenario in scenarios:
                print(f"\n{title}")
                await scenario()
        finally:
            await demo.clean_up()
    print(f"\n{'ALL THREE WORK' if not failed else f'{len(failed)} CHECK(S) FAILED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--secret", default="whsec_aiopen_r2_test")
    args = parser.parse_args()
    sys.exit(asyncio.run(main(args.base_url, args.secret)))
