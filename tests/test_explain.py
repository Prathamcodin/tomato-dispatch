"""Why this rider? What the engine noted down, and what people are told (app/dispatch/explain.py)."""

import uuid

import pytest

from app.core.config import settings
from app.dispatch.engine import dispatch_order
from app.dispatch.explain import explain
from app.models import OrderEvent
from tests.helpers import accept, actors, an_admin, auth, give, open_offers, ping, put_restaurant_at, ready_order, set_status, sql

KITCHEN, KM = (12.97, 77.59), 1 / 111.195


async def told(client, order: dict, who: dict) -> list[str]:
    r = await client.get(f"/api/orders/{order['id']}/dispatch", headers=auth(who))
    assert r.status_code == 200, r.text
    return [step["text"] for step in r.json()["steps"]]


async def scene(client, riders: int, capacity: int = 1, restaurants: int = 1) -> dict:
    a = await actors(client, riders=riders, capacity=capacity, restaurants=restaurants)
    await put_restaurant_at(a["restaurants"][0], *KITCHEN)
    return a


async def at(client, rider: dict, km: float) -> None:
    await ping(client, rider, KITCHEN[0] + km * KM, KITCHEN[1])


async def test_the_nearest_free_rider_and_who_would_have_been_next(client):
    a = await scene(client, riders=3)
    for rider, km in zip(a["riders"], (0.4, 1.2, 2.5), strict=True):
        await at(client, rider, km)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0], drop=KITCHEN)
    await dispatch_order(uuid.UUID(order["id"]))
    assert await told(client, order, an_admin()) == ["Asked rider A, 400 m: the nearest of 3 free riders. Next would be rider B (1.2 km)."]
    (offer,) = await open_offers(client, a["riders"][0])
    assert (await accept(client, a["riders"][0], offer["offer_id"])).status_code == 200
    assert (await told(client, order, an_admin()))[-1] == "Rider A accepted, and carries 1 of at most 1 orders now."


async def test_why_not_somebody_who_was_nearer(client):
    a = await scene(client, riders=3)
    cust, rest = a["customers"][0], a["restaurants"][0]
    full, silent, chosen = a["riders"]
    await at(client, full, 0.1)
    await give(client, await ready_order(client, cust, rest, drop=KITCHEN), full)
    await at(client, silent, 0.2)
    order = await ready_order(client, cust, rest, drop=KITCHEN)
    assert str((await dispatch_order(uuid.UUID(order["id"]))).rider_id) == silent["id"]
    (offer,) = await open_offers(client, silent)
    assert (await client.post(f"/api/riders/{silent['id']}/offers/{offer['offer_id']}/decline", headers=auth(silent))).status_code == 200
    await at(client, chosen, 1.5)
    assert str((await dispatch_order(uuid.UUID(order["id"]))).rider_id) == chosen["id"]
    first, declined, second = await told(client, order, an_admin())
    assert first == "Asked rider A, 200 m: the nearest one who can take it. Rider B is nearer (100 m), but has no room for another order."
    assert declined == "Rider A declined, so the next one is asked."
    assert second == (
        "Asked rider C, 1.5 km: the nearest one who can take it. Rider B is nearer (100 m), but has no room for another order. "
        "Rider A is nearer (200 m), but was asked about this order a moment ago and let it go."
    )


async def test_two_orders_on_one_trip_a_detour_and_a_handover(client):
    a = await scene(client, riders=2, capacity=2, restaurants=2)
    cust, (rest, _), (busy, idle) = a["customers"][0], a["restaurants"], a["riders"]
    await at(client, busy, 0)
    await give(client, await ready_order(client, cust, rest, drop=(KITCHEN[0] + 3 * KM, KITCHEN[1])), busy)
    await at(client, idle, 1.5)
    same_way = await ready_order(client, cust, rest, drop=(KITCHEN[0] + 3.3 * KM, KITCHEN[1]))
    assert str((await dispatch_order(uuid.UUID(same_way["id"]))).rider_id) == busy["id"]
    assert "goes the same way: one trip for both" in (await told(client, same_way, an_admin()))[0]
    # The other way it would be a long detour, so the free rider is asked, and we say why not the nearer one.
    await sql("DELETE FROM offers WHERE status = 'PENDING'")
    await sql("UPDATE orders SET status = 'CANCELLED' WHERE id = :id", id=uuid.UUID(same_way["id"]))
    other_way = await ready_order(client, cust, rest, drop=(KITCHEN[0] - 3.3 * KM, KITCHEN[1]))
    assert str((await dispatch_order(uuid.UUID(other_way["id"]))).rider_id) == idle["id"]
    assert "Rider B is nearer (right there), but has other stops first and would bring it later." in (await told(client, other_way, an_admin()))[0]
    # A rider found for one order goes to another one that has waited longer.
    await sql("UPDATE offers SET status = 'EXPIRED', created_at = now() - interval '5 minutes' WHERE status = 'PENDING'")
    await sql("UPDATE orders SET ready_at = now() - interval '20 minutes' WHERE id = :id", id=uuid.UUID(other_way["id"]))
    new = await ready_order(client, cust, rest, drop=(KITCHEN[0] - 3 * KM, KITCHEN[1]))
    assert (await dispatch_order(uuid.UUID(new["id"]))).outcome == "gave_way"
    assert (await told(client, other_way, an_admin()))[-1].endswith("They were found for another order, but this one has waited longer and needs them more.")


async def test_when_there_is_nobody(client):
    a = await scene(client, riders=1)
    orders = [await ready_order(client, a["customers"][0], a["restaurants"][0], drop=KITCHEN) for _ in range(3)]
    await dispatch_order(uuid.UUID(orders[0]["id"]))
    (text,) = await told(client, orders[0], an_admin())
    assert text.startswith("Nobody within 12 km has room for another order.")  # three orders and no rider: a surge
    await at(client, a["riders"][0], 9.0)
    await dispatch_order(uuid.UUID(orders[0]["id"]))
    assert (await told(client, orders[0], an_admin()))[-1] == (
        "Asked rider A, 9.0 km: the only free rider in range. It is busy here: 3 orders waiting, no free riders nearby, so we look up to 12 km away."
    )


def event(what: str, rider: str | None = "a", **data: object) -> OrderEvent:
    return OrderEvent(type=what, created_at=None, data={"rider_id": rider, **data} if rider else data)


CALM = {"level": "normal", "demand": 1, "supply": 3}


@pytest.mark.parametrize(
    ("what", "text"),
    [
        (event("offer_created", distance_km=0.029, surge=CALM, why={"free": 1}), "Asked rider A, right there: the only free rider in range."),
        (event("offer_created", distance_km=0.03, surge=CALM, why={"free": 2}), "Asked rider A, 30 m: the nearest of 2 free riders."),
        (event("offer_created", distance_km=0.94, surge=CALM), "Asked rider A, 940 m: the only free rider in range."),
        (event("offer_created", distance_km=0.96, surge=CALM), "Asked rider A, 1.0 km: the only free rider in range."),
        (event("offer_created", distance_km=0.5, score=2.4, surge=CALM), "Asked rider A, 500 m. They have another stop first, and still nobody could bring it sooner."),
        (event("offer_created", distance_km=0.5, score=0.5, surge=CALM, why={"free": 1, "nearer": [{"rider_id": "b", "distance_km": 0.1, "why": "taken"}]}),
         "Asked rider A, 500 m: the nearest one who can take it. Rider B is nearer (100 m), but was given another order at that very moment."),
        (event("offer_created", distance_km=2, surge={"level": "busy", "demand": 3, "supply": 2}, why={"free": 1}),
         "Asked rider A, 2.0 km: the only free rider in range. It is busy here: 3 orders waiting, 2 free riders nearby."),
        (event("offer_created", distance_km=9, surge={"level": "surge", "demand": 3, "supply": 0}, why={"free": 1}),
         "Asked rider A, 9.0 km: the only free rider in range. It is busy here: 3 orders waiting, no free riders nearby, so we look up to 12 km away."),
        (event("offer_expired", reason="timeout"), "Rider A did not answer in time, so the next one is asked."),
        (event("offer_expired", reason="rider_offline"), "Rider A went offline, so the next one is asked."),
        (event("offer_declined"), "Rider A declined, so the next one is asked."),
        (event("no_rider_available", None, surge=CALM), "Nobody within 8 km has room for another order. We keep looking, and whoever gets a free place is asked at once."),
        (event("no_rider_available", None, surge={"level": "surge"}), "Nobody within 12 km has room for another order. We keep looking, and whoever gets a free place is asked at once."),
        (event("rider_assigned", rider_load=2, capacity=2), "Rider A accepted, and carries 2 of at most 2 orders now."),
        (event("rider_released"), "The order was taken back from rider A, and somebody else is looked for."),
    ],
)  # fmt: skip
def test_every_step_in_words(what, text):
    told = explain([what])
    assert [step["text"] for step in told["steps"]] == [text] and told["steps"][0]["numbers"] == what.data
    assert told["riders"] in ({}, {"A": "a"}, {"A": "a", "B": "b"}) and told["steps"][0]["rider_id"] == what.data.get("rider_id")


def test_a_rider_keeps_their_letter_and_the_rest_of_the_history_is_left_out():
    asked = [event("offer_created", f"r{i}", distance_km=1, surge=CALM) for i in range(28)]
    told = explain([event("status_changed", None), *asked, event("offer_declined", "r1"), event("order_placed", None)])
    assert len(told["steps"]) == 29 and told["steps"][-1]["text"].startswith("Rider B declined")
    assert (told["riders"]["Z"], told["riders"]["27"], told["riders"]["28"]) == ("r25", "r26", "r27")
    actor = uuid.uuid4()
    declined = OrderEvent(type="offer_declined", created_at=None, data={}, actor_role="rider", actor_id=actor)
    assert explain([declined])["riders"] == {"A": str(actor)}  # some events say who only as the one who did it


@pytest.mark.parametrize("test_run", [True, False])
async def test_who_may_read_it(client, monkeypatch, test_run):
    """It says where riders were who have nothing to do with the order. In a test run they are made up; otherwise only ops see it."""
    a = await scene(client, riders=1)
    await at(client, a["riders"][0], 0.4)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0], drop=KITCHEN)
    await dispatch_order(uuid.UUID(order["id"]))
    monkeypatch.setattr(settings, "eval_mode", test_run)
    url = f"/api/orders/{order['id']}/dispatch"
    for who in (a["customers"][0], a["restaurants"][0]):
        assert (await client.get(url, headers=auth(who))).status_code == (200 if test_run else 403)
    stranger = (await actors(client))["customers"][0] if test_run else {"token": "x"}
    assert (await client.get(url, headers=auth(stranger))).status_code in (401, 403)
    assert (await client.get(url, headers=auth(an_admin()))).status_code == 200
    if test_run:
        await sql("UPDATE orders SET fleet = NULL")  # somebody's real order, on a server in test mode
        assert (await client.get(url, headers=auth(a["customers"][0]))).status_code == 403
    assert (await set_status(client, order, a["restaurants"][0], "CANCELLED")).status_code == 200
