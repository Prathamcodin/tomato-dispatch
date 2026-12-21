"""Test hook used by the automated graders: create many actors at once and hand back their tokens.

Only mounted when EVAL_MODE=true; otherwise the route does not exist (404).

A call that creates riders and restaurants together makes them a fleet of their own. Without that, a test run in
the same place would inherit the orders still waiting from the last one, and its riders would be busy with those.
"""

import random
import uuid

from fastapi import APIRouter, Depends
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.geo import random_point_near
from app.core.security import create_token
from app.models import Customer, Restaurant, Rider, User
from app.schemas import ActorsIn, ActorsOut

router = APIRouter(prefix="/api/eval", tags=["Eval (test hook)"])


@router.post("/actors", response_model=ActorsOut, summary="Create riders, restaurants and customers near a point")
async def create_actors(body: ActorsIn, session: AsyncSession = Depends(get_session)) -> dict:
    """Riders start offline: they come online with their first location ping. Restaurants created here
    confirm paid orders automatically (auto-accept), so a payment moves an order straight to ACCEPTED;
    a restaurant repeating ACCEPTED afterwards gets a harmless 200."""
    rng = random.Random()
    lat0, lng0 = body.near.lat, body.near.lng
    batch = uuid.uuid4().hex[:6]
    fleet = uuid.uuid4().hex if body.riders and body.restaurants else None
    users: list[dict] = []
    riders: list[dict] = []
    restaurants: list[dict] = []
    customers: list[dict] = []
    admins: list[dict] = []

    for i in range(body.riders):
        rid = uuid.uuid4()
        lat, lng = random_point_near(lat0, lng0, body.radius_km, rng)
        users.append({"id": rid, "role": "rider", "name": f"Rider {batch}-{i + 1}"})
        riders.append({"id": rid, "name": f"Rider {batch}-{i + 1}", "capacity": body.rider_capacity, "active_orders": 0, "fleet": fleet, "_lat": lat, "_lng": lng})
    for i in range(body.restaurants):
        rid = uuid.uuid4()
        lat, lng = random_point_near(lat0, lng0, min(body.radius_km, 2.0), rng)
        name = f"Kitchen {batch}-{i + 1}"
        users.append({"id": rid, "role": "restaurant", "name": name})
        restaurants.append({"id": rid, "name": name, "lat": lat, "lng": lng, "prep_minutes": rng.randint(8, 20), "auto_accept": True, "fleet": fleet})
    for i in range(body.customers):
        cid = uuid.uuid4()
        lat, lng = random_point_near(lat0, lng0, body.radius_km * 1.3, rng)
        users.append({"id": cid, "role": "customer", "name": f"Customer {batch}-{i + 1}"})
        customers.append({"id": cid, "name": f"Customer {batch}-{i + 1}", "lat": lat, "lng": lng})
    for i in range(body.admins):
        aid = uuid.uuid4()
        users.append({"id": aid, "role": "admin", "name": f"Admin {batch}-{i + 1}"})
        admins.append({"id": aid})

    async with session.begin():
        if users:
            await session.execute(insert(User), users)
        if riders:
            await session.execute(insert(Rider), [{k: v for k, v in r.items() if not k.startswith("_")} for r in riders])
        if restaurants:
            await session.execute(insert(Restaurant), restaurants)
        if customers:
            await session.execute(insert(Customer), customers)

    return {
        "riders": [
            {"id": str(r["id"]), "token": create_token(r["id"], "rider"), "capacity": r["capacity"], "lat": r["_lat"], "lng": r["_lng"]}
            for r in riders
        ],
        "restaurants": [
            {"id": str(r["id"]), "token": create_token(r["id"], "restaurant"), "name": r["name"], "lat": r["lat"], "lng": r["lng"]}
            for r in restaurants
        ],
        "customers": [
            {"id": str(c["id"]), "token": create_token(c["id"], "customer"), "name": c["name"], "lat": c["lat"], "lng": c["lng"]}
            for c in customers
        ],
        "admins": [{"id": str(a["id"]), "token": create_token(a["id"], "admin")} for a in admins],
    }
