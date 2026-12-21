"""Restaurant menus. Once a restaurant has one, order prices come from here and nowhere else."""

import uuid

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_read_session, get_session
from app.core.errors import Forbidden, NotFound
from app.core.security import Principal, current_principal, require_roles
from app.models import Restaurant
from app.schemas import ErrorResponse, MenuIn, MenuOut

router = APIRouter(prefix="/api/restaurants", tags=["Restaurants"])
NOT_FOUND = {404: {"model": ErrorResponse, "description": "No such restaurant"}}


async def _restaurant(session: AsyncSession, restaurant_id: uuid.UUID) -> Restaurant:
    restaurant = await session.get(Restaurant, restaurant_id)
    if restaurant is None:
        raise NotFound("Restaurant not found", code="RESTAURANT_NOT_FOUND")
    return restaurant


@router.get("/{restaurant_id}/menu", response_model=MenuOut, summary="A restaurant's menu", responses=NOT_FOUND)
async def get_menu(
    restaurant_id: uuid.UUID,
    _: Principal = Depends(current_principal),
    session: AsyncSession = Depends(get_read_session),
) -> dict:
    restaurant = await _restaurant(session, restaurant_id)
    return {"restaurant_id": str(restaurant.id), "items": restaurant.menu or []}


@router.put("/{restaurant_id}/menu", response_model=MenuOut, summary="Publish a menu (replaces the old one)", responses=NOT_FOUND)
async def put_menu(
    restaurant_id: uuid.UUID,
    body: MenuIn,
    principal: Principal = Depends(require_roles("restaurant", "admin")),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """From now on orders are priced from this menu: prices sent by customers are ignored, and items that are
    not on it are refused."""
    if not principal.is_admin and principal.id != restaurant_id:
        raise Forbidden("You can only change your own menu", code="NOT_YOUR_RESTAURANT")
    async with session.begin():
        restaurant = await _restaurant(session, restaurant_id)
        restaurant.menu = [{"id": i.id, "name": i.name, "price": str(i.price)} for i in body.items]
    return {"restaurant_id": str(restaurant.id), "items": restaurant.menu}
