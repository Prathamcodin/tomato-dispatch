"""JWT auth, roles and password hashing."""

import asyncio
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings
from app.core.errors import Forbidden, Unauthorized

ROLES = ("customer", "restaurant", "rider", "admin")
JWT_ALGORITHM = "HS256"
JWT_ISSUER = "tomato"

# Argon2id with the OWASP minimum (19 MiB, 2 passes). Hashing is slow on purpose, so it runs in its own two
# threads: a burst of logins queues there instead of freezing every other request or eating all the memory.
_hasher = PasswordHasher(time_cost=2, memory_cost=19_456, parallelism=1)
_hash_threads = ThreadPoolExecutor(max_workers=2, thread_name_prefix="argon2")
_NOBODY = _hasher.hash("no account has this password")


def _verify(password_hash: str | None, password: str) -> bool:
    try:
        # Unknown accounts are checked too, against a dummy, so the answer takes the same time either way.
        return _hasher.verify(password_hash or _NOBODY, password) and password_hash is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


async def hash_password(password: str) -> str:
    return await asyncio.get_running_loop().run_in_executor(_hash_threads, _hasher.hash, password)


async def verify_password(password_hash: str | None, password: str) -> bool:
    return await asyncio.get_running_loop().run_in_executor(_hash_threads, _verify, password_hash, password)


@dataclass(frozen=True)
class Principal:
    id: uuid.UUID
    role: str
    read_only: bool = False  # may look at whatever the role may, and change nothing
    expires_at: float = field(default=math.inf, compare=False)  # with their token

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def expired(self) -> bool:
        return time.time() >= self.expires_at


def create_token(user_id: uuid.UUID, role: str, ttl_seconds: int | None = None, *, read_only: bool = False) -> str:
    now = int(time.time())
    payload = {
        "sub": str(user_id),
        "role": role,
        "iat": now,
        "exp": now + (ttl_seconds or settings.jwt_ttl_seconds),
        "iss": JWT_ISSUER,
        **({"read_only": True} if read_only else {}),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> Principal:
    principal = _decode(token, settings.jwt_secret)
    if principal.expired:
        raise Unauthorized("Token has expired", code="TOKEN_EXPIRED")
    return principal


@lru_cache(maxsize=20_000)  # riders send the same token every few seconds; failures are not cached
def _decode(token: str, secret: str) -> Principal:
    try:
        data = jwt.decode(
            token,
            secret,
            algorithms=[JWT_ALGORITHM],
            issuer=JWT_ISSUER,
            leeway=60,  # the server that issued it may have a clock ahead of ours. When it ends, we go by the second: see expired
            options={"require": ["sub", "role", "exp"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise Unauthorized("Token has expired", code="TOKEN_EXPIRED") from exc
    except jwt.InvalidTokenError as exc:
        raise Unauthorized("Invalid token", code="INVALID_TOKEN") from exc
    role = data.get("role")
    if role not in ROLES:
        raise Unauthorized("Invalid token role", code="INVALID_TOKEN")
    try:
        user_id = uuid.UUID(str(data["sub"]))
    except ValueError as exc:
        raise Unauthorized("Invalid token subject", code="INVALID_TOKEN") from exc
    return Principal(user_id, role, read_only=bool(data.get("read_only")), expires_at=float(data["exp"]))


bearer = HTTPBearer(auto_error=False, description="JWT from /api/auth/login or /api/eval/actors")


async def whoever_asks(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> Principal:
    """Only for requests that change nothing. All others want current_principal."""
    if creds is None or not creds.credentials:
        raise Unauthorized("Missing bearer token", code="AUTH_REQUIRED")
    return decode_token(creds.credentials)


async def current_principal(request: Request, principal: Principal = Depends(whoever_asks)) -> Principal:
    """Every endpoint with a login comes through here, so none can forget that some logins may only look."""
    if principal.read_only and request.method not in ("GET", "HEAD"):
        raise Forbidden("This login may look at everything and change nothing", code="READ_ONLY")
    return principal


async def current_principal_stream(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> Principal:
    """For SSE endpoints: browsers' EventSource cannot send headers, so ?token= is accepted too."""
    token = creds.credentials if creds else None
    token = token or request.query_params.get("token") or request.query_params.get("access_token")
    if not token:
        raise Unauthorized("Missing bearer token", code="AUTH_REQUIRED")
    return decode_token(token)


def require_roles(*roles: str, changes_nothing: bool = False) -> Callable[..., Awaitable[Principal]]:
    """changes_nothing: a POST that only asks something, so that a login that may only look can use it."""

    async def dependency(principal: Principal = Depends(whoever_asks if changes_nothing else current_principal)) -> Principal:
        if principal.role not in roles:
            raise Forbidden(
                f"This action needs one of these roles: {', '.join(roles)}",
                code="FORBIDDEN_ROLE",
                details={"your_role": principal.role, "allowed": list(roles)},
            )
        return principal

    return dependency
