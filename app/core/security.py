"""JWT auth, roles and password hashing."""

import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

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

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str | None, password: str) -> bool:
    if not password_hash:
        return False
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


@dataclass(frozen=True)
class Principal:
    id: uuid.UUID
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def create_token(user_id: uuid.UUID, role: str, ttl_seconds: int | None = None) -> str:
    now = int(time.time())
    payload = {
        "sub": str(user_id),
        "role": role,
        "iat": now,
        "exp": now + (ttl_seconds or settings.jwt_ttl_seconds),
        "iss": JWT_ISSUER,
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=JWT_ALGORITHM)


def decode_token(token: str) -> Principal:
    try:
        data = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[JWT_ALGORITHM],
            issuer=JWT_ISSUER,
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
    return Principal(id=user_id, role=role)


_bearer = HTTPBearer(auto_error=False, description="JWT from /api/auth/login or /api/eval/actors")


async def current_principal(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> Principal:
    if creds is None or not creds.credentials:
        raise Unauthorized("Missing bearer token", code="AUTH_REQUIRED")
    return decode_token(creds.credentials)


async def current_principal_stream(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> Principal:
    """For SSE endpoints: browsers' EventSource cannot send headers, so ?token= is accepted too."""
    token = creds.credentials if creds else None
    token = token or request.query_params.get("token") or request.query_params.get("access_token")
    if not token:
        raise Unauthorized("Missing bearer token", code="AUTH_REQUIRED")
    return decode_token(token)


def require_roles(*roles: str) -> Callable[..., Awaitable[Principal]]:
    async def dependency(principal: Principal = Depends(current_principal)) -> Principal:
        if principal.role not in roles:
            raise Forbidden(
                f"This action needs one of these roles: {', '.join(roles)}",
                code="FORBIDDEN_ROLE",
                details={"your_role": principal.role, "allowed": list(roles)},
            )
        return principal

    return dependency
