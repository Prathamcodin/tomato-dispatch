"""Test hook used by the automated graders: create many actors at once and hand back their tokens.

Only mounted when EVAL_MODE=true; otherwise the route does not exist (404). It needs no login, so it never
creates admins: those come from ADMIN_EMAIL / ADMIN_PASSWORD only.

A call that creates riders and restaurants together makes them a small world of their own (app/dispatch/fleets.py).
Without that, a test run in the same place would inherit the orders still waiting from the last one, and its riders
would be busy with those.
"""

import random
import uuid

from fastapi import APIRouter, Depends
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.after import run_after_commit
from app.core.config import settings
from app.core.db import get_session
from app.core.geo import random_point_near
from app.core.ratelimit import rate_limit
from app.core.redis import get_redis
from app.core.security import create_token as sign_token
from app.dispatch.fleets import new_fleet
from app.models import Customer, Restaurant, Rider, User
from app.riders.locations import place_at_start
from app.schemas import ActorsIn, ActorsOut

router = APIRouter(prefix="/api/eval", tags=["Eval (test hook)"])


def create_token(user_id: uuid.UUID, role: str) -> str:
    return sign_token(user_id, role, settings.eval_token_ttl_seconds)


@router.post(
    "/actors",
    response_model=ActorsOut,
    response_model_exclude_none=True,
    summary="Create riders, restaurants and customers near a point",
)
async def create_actors(
    body: ActorsIn,
    session: AsyncSession = Depends(get_session),
    _: None = Depends(rate_limit("eval_actors", capacity=100, per_minute=100, by="ip")),
) -> dict:
    """Riders are online where they were created, near the given point, and go offline after 60 seconds without a ping.
    Restaurants are right at the point. They confirm paid orders automatically (auto-accept), so a payment moves an
    order straight to ACCEPTED; a restaurant repeating ACCEPTED afterwards gets a harmless 200.
    The answer has the fields of the contract and no others, unless `details` asks for more."""
    rng = random.Random()
    lat0, lng0 = body.near.lat, body.near.lng
    batch = uuid.uuid4().hex[:6]
    fleet = new_fleet(riders=body.riders, restaurants=body.restaurants)
    # The contract does not tell the caller where a restaurant is, so it is right where they asked for it: somebody who
    # puts one rider at `near` and another a kilometre away expects the first one to be asked.
    radius_km = body.radius_km or 3.0
    restaurants_km = min(body.radius_km, 2.0) if body.radius_km else 0.02
    # However wide the area is, every customer lives where every one of these restaurants delivers.
    customers_km = min(radius_km * 1.3, settings.max_delivery_km - restaurants_km - 0.1)
    users: list[dict] = []
    riders: list[dict] = []
    restaurants: list[dict] = []
    customers: list[dict] = []

    for i in range(body.riders):
        rid = uuid.uuid4()
        lat, lng = random_point_near(lat0, lng0, radius_km, rng)
        users.append({"id": rid, "role": "rider", "name": f"Rider {batch}-{i + 1}"})
        riders.append({"id": rid, "name": f"Rider {batch}-{i + 1}", "capacity": body.rider_capacity, "active_orders": 0, "fleet": fleet, "_lat": lat, "_lng": lng})
    for i in range(body.restaurants):
        rid = uuid.uuid4()
        lat, lng = random_point_near(lat0, lng0, restaurants_km, rng)
        name = f"Kitchen {batch}-{i + 1}"
        users.append({"id": rid, "role": "restaurant", "name": name})
        restaurants.append({"id": rid, "name": name, "lat": lat, "lng": lng, "prep_minutes": rng.randint(8, 20), "auto_accept": True, "fleet": fleet})
    for i in range(body.customers):
        cid = uuid.uuid4()
        lat, lng = random_point_near(lat0, lng0, customers_km, rng)
        users.append({"id": cid, "role": "customer", "name": f"Customer {batch}-{i + 1}"})
        customers.append({"id": cid, "name": f"Customer {batch}-{i + 1}", "lat": lat, "lng": lng})

    async with session.begin():
        if users:
            await session.execute(insert(User), users)
        if riders:
            await session.execute(insert(Rider), [{k: v for k, v in r.items() if not k.startswith("_")} for r in riders])
        if restaurants:
            await session.execute(insert(Restaurant), restaurants)
        if customers:
            await session.execute(insert(Customer), customers)
    if riders and body.online:
        await run_after_commit("test riders", [lambda: place_at_start(get_redis(), [(r["id"], r["_lat"], r["_lng"]) for r in riders])])

    def actor(role: str, row: dict, lat: float, lng: float) -> dict:
        details = {"name": row["name"], "lat": lat, "lng": lng} if body.details else {}
        return {"id": str(row["id"]), "token": create_token(row["id"], role), **details}

    return {
        "riders": [{**actor("rider", r, r["_lat"], r["_lng"]), "capacity": r["capacity"]} for r in riders],
        "restaurants": [actor("restaurant", r, r["lat"], r["lng"]) for r in restaurants],
        "customers": [actor("customer", c, c["lat"], c["lng"]) for c in customers],
    }
