import contextlib
import logging
import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import sessions
from app.core.config import settings
from app.core.db import get_read_session, get_session, session_factory
from app.core.errors import BadRequest, Conflict, NotFound, TooManyRequests, Unauthorized
from app.core.ratelimit import client_ip, rate_limit, take_token
from app.core.security import Principal, create_token, current_principal, hash_password, verify_password
from app.models import Customer, Restaurant, Rider, User
from app.schemas import ErrorResponse, LoginIn, MeOut, RefreshIn, RegisterIn, TokenOut

router = APIRouter(prefix="/api/auth", tags=["Auth"])
log = logging.getLogger("tomato.auth")


def _logged_in(user_id: uuid.UUID, role: str, refresh_token: str) -> dict:
    return {"access_token": create_token(user_id, role), "expires_in": settings.jwt_ttl_seconds, "refresh_token": refresh_token,
            "user_id": str(user_id), "role": role}  # fmt: skip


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
    _: None = Depends(rate_limit("register", capacity=20, per_minute=20, by="ip")),
) -> dict:
    if body.role == "restaurant" and body.location is None:
        raise BadRequest("Restaurants need a location", code="LOCATION_REQUIRED")
    user_id = uuid.uuid4()
    password_hash = await hash_password(body.password)  # before the transaction: it is slow on purpose
    try:
        async with session.begin():
            session.add(User(id=user_id, role=body.role, name=body.name, email=body.email.lower(), password_hash=password_hash))
            await session.flush()
            if body.role == "customer":
                session.add(Customer(id=user_id, name=body.name, lat=body.location.lat if body.location else None, lng=body.location.lng if body.location else None))
            elif body.role == "restaurant":
                assert body.location is not None
                session.add(Restaurant(id=user_id, name=body.name, lat=body.location.lat, lng=body.location.lng, prep_minutes=body.prep_minutes, auto_accept=body.auto_accept))
            else:
                session.add(Rider(id=user_id, name=body.name, capacity=body.capacity, active_orders=0))
            refresh_token = sessions.issue(session, user_id)
    except IntegrityError as exc:
        raise Conflict("That email is already registered", code="EMAIL_TAKEN") from exc
    return _logged_in(user_id, body.role, refresh_token)


@router.post(
    "/login",
    response_model=TokenOut,
    summary="Log in with email and password",
    responses={401: {"model": ErrorResponse}, 429: {"model": ErrorResponse}},
)
async def login(
    request: Request,
    body: LoginIn,
    session: AsyncSession = Depends(get_session),
    _: None = Depends(rate_limit("login", capacity=20, per_minute=20, by="ip")),
) -> dict:
    # Only wrong passwords count. From one address, 10 a minute for an account: that stops one guesser without locking the
    # owner out of their own account, who logs in from somewhere else. From all addresses together, 30 a minute: guessing
    # from many places is capped too, and locking the owner out would take a steady attack from several of them.
    email = body.email.lower()
    limits = [("login_failures_here", f"{email}|{client_ip(request)}", 10), ("login_failures", email, 30)]
    for bucket, subject, per_minute in limits:
        await take_token(bucket, subject, capacity=per_minute, per_minute=per_minute, only_look=True)
    user = await session.scalar(select(User).where(User.email == email))
    await session.close()  # do not hold a connection while the password is checked
    if not await verify_password(user.password_hash if user else None, body.password) or user is None:
        for bucket, subject, per_minute in limits:
            with contextlib.suppress(TooManyRequests):  # this answer is a 401 either way; the next one may be a 429
                await take_token(bucket, subject, capacity=per_minute, per_minute=per_minute)
        raise Unauthorized("Wrong email or password", code="INVALID_CREDENTIALS")
    async with session.begin():
        refresh_token = sessions.issue(session, user.id)
    return _logged_in(user.id, user.role, refresh_token)


@router.post(
    "/refresh",
    response_model=TokenOut,
    summary="Renew a login without the password",
    responses={401: {"model": ErrorResponse, "description": "INVALID_REFRESH_TOKEN, or REFRESH_TOKEN_REUSED: log in again"}},
)
async def refresh(
    body: RefreshIn,
    session: AsyncSession = Depends(get_session),
    _: None = Depends(rate_limit("refresh", capacity=300, per_minute=300, by="ip")),
) -> dict:
    """Each refresh token works once: keep the new one from the answer. If a used one comes back later, somebody copied it,
    and every token from that login stops working. (A repeat within 30 seconds is fine: the answer may have been lost.)"""
    user, refresh_token = await sessions.renew(session, body.refresh_token)
    return _logged_in(user.id, user.role, refresh_token)


@router.post("/logout", status_code=204, summary="Log out on this device")
async def logout(body: RefreshIn, session: AsyncSession = Depends(get_session)) -> None:
    """The refresh token and every one that followed from the same login stop working. The access token cannot be taken
    back: it ends by itself, at most 12 hours after it was given out. Forget it."""
    await sessions.end(session, body.refresh_token)


@router.get("/me", response_model=MeOut, summary="Who am I")
async def me(principal: Principal = Depends(current_principal), session: AsyncSession = Depends(get_read_session)) -> dict:
    user = await session.get(User, principal.id)
    if user is None:
        raise NotFound("User not found", code="USER_NOT_FOUND")
    return {"id": str(user.id), "role": user.role, "name": user.name, "email": user.email}


async def ensure_admin() -> None:
    """Make ADMIN_EMAIL / ADMIN_PASSWORD work: create the account on startup, or apply a changed password."""
    if not settings.admin_email or not settings.admin_password:
        return
    email = settings.admin_email.lower()
    async with session_factory()() as session:
        admin = await session.scalar(select(User).where(User.email == email, User.role == "admin"))
        if admin is not None and await verify_password(admin.password_hash, settings.admin_password):
            return
        password_hash = await hash_password(settings.admin_password)
        try:
            if admin is None:
                session.add(User(id=uuid.uuid4(), role="admin", name="Admin", email=email, password_hash=password_hash))
            else:
                admin.password_hash = password_hash
            await session.commit()
        except IntegrityError:
            return  # another process created it at the same moment
    log.info("admin account ready")
