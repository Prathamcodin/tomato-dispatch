import logging
import uuid

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db import get_session, session_factory
from app.core.errors import BadRequest, Conflict, NotFound, Unauthorized
from app.core.ratelimit import rate_limit
from app.core.security import Principal, create_token, current_principal, hash_password, verify_password
from app.models import Customer, Restaurant, Rider, User
from app.schemas import ErrorResponse, LoginIn, MeOut, RegisterIn, TokenOut

router = APIRouter(prefix="/api/auth", tags=["Auth"])
log = logging.getLogger("tomato.auth")


@router.post(
    "/register",
    response_model=TokenOut,
    status_code=201,
    summary="Sign up as a customer, restaurant or rider",
    responses={409: {"model": ErrorResponse, "description": "Email already registered"}},
)
async def register(
    body: RegisterIn,
    session: AsyncSession = Depends(get_session),
    _: None = Depends(rate_limit("register", capacity=10, per_minute=10, by="ip")),
) -> dict:
    if body.role in ("restaurant",) and body.location is None:
        raise BadRequest("Restaurants need a location", code="LOCATION_REQUIRED")
    user_id = uuid.uuid4()
    try:
        async with session.begin():
            session.add(User(id=user_id, role=body.role, name=body.name, email=body.email.lower(), password_hash=hash_password(body.password)))
            await session.flush()
            if body.role == "customer":
                session.add(Customer(id=user_id, name=body.name, lat=body.location.lat if body.location else None, lng=body.location.lng if body.location else None))
            elif body.role == "restaurant":
                assert body.location is not None
                session.add(Restaurant(id=user_id, name=body.name, lat=body.location.lat, lng=body.location.lng, prep_minutes=body.prep_minutes, auto_accept=body.auto_accept))
            else:
                session.add(Rider(id=user_id, name=body.name, capacity=body.capacity, active_orders=0))
    except IntegrityError as exc:
        raise Conflict("That email is already registered", code="EMAIL_TAKEN") from exc
    return {"access_token": create_token(user_id, body.role), "user_id": str(user_id), "role": body.role}


@router.post(
    "/login",
    response_model=TokenOut,
    summary="Log in with email and password",
    responses={401: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
)
async def login(
    body: LoginIn,
    session: AsyncSession = Depends(get_session),
    _: None = Depends(rate_limit("login", capacity=10, per_minute=10, by="ip")),
) -> dict:
    user = await session.scalar(select(User).where(User.email == body.email.lower()))
    if user is None or not verify_password(user.password_hash, body.password):
        raise Unauthorized("Wrong email or password", code="INVALID_CREDENTIALS")
    return {"access_token": create_token(user.id, user.role), "user_id": str(user.id), "role": user.role}


@router.get("/me", response_model=MeOut, summary="Who am I")
async def me(principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_session)) -> dict:
    user = await session.get(User, principal.id)
    if user is None:
        raise NotFound("User not found", code="USER_NOT_FOUND")
    return {"id": str(user.id), "role": user.role, "name": user.name, "email": user.email}


async def ensure_admin() -> None:
    """Create the admin account from ADMIN_EMAIL / ADMIN_PASSWORD on startup, if set and missing."""
    if not settings.admin_email or not settings.admin_password:
        return
    try:
        async with session_factory()() as session:
            async with session.begin():
                exists = await session.scalar(select(User.id).where(User.email == settings.admin_email.lower()))
                if exists:
                    return
                session.add(User(id=uuid.uuid4(), role="admin", name="Admin", email=settings.admin_email.lower(), password_hash=hash_password(settings.admin_password)))
    except IntegrityError:
        return  # another process created it at the same moment
    log.info("admin account created", extra={"data": {"email": settings.admin_email}})
