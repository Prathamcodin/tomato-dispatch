"""Refresh tokens: stay logged in for a month without a password, and still be able to log out.

An access token is only signed, so it cannot be taken back: that is why it ends after half a day. A refresh token is a random
number that is looked up in the database, where only its hash is kept, so somebody who reads the database cannot use it.

Each one works once and is replaced by the next (rotation). All that follow from one login are a family. If a token comes a
second time, two people hold it, the owner and a thief, and nobody can tell who is who: the whole family ends, and the
owner logs in again. One exception: within GRACE_SECONDS a repeat gets a new token, because a phone that lost the answer
asks again.
"""

import hashlib
import secrets
import uuid
from datetime import timedelta

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import Unauthorized
from app.core.time import utcnow
from app.models import RefreshToken, User

GRACE_SECONDS = 30


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()  # fast is fine: 256 random bits cannot be guessed


def issue(session: AsyncSession, user_id: uuid.UUID, family: uuid.UUID | None = None) -> str:
    """Add a token to this session (the caller commits) and return it. It is never readable again."""
    token = secrets.token_urlsafe(32)
    expires_at = utcnow() + timedelta(days=settings.refresh_ttl_days)
    session.add(RefreshToken(token_hash=_hash(token), family=family or uuid.uuid4(), user_id=user_id, expires_at=expires_at))
    return token


async def _take_turns(session: AsyncSession, token: str) -> uuid.UUID | None:
    """The token's family, or None. Until the transaction ends, nothing else happens to that family. Without this, a renewal
    under way could add its new token just after a logout, or the end of a stolen login, had deleted all the others."""
    family = await session.scalar(select(RefreshToken.family).where(RefreshToken.token_hash == _hash(token)))
    if family is not None:
        await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:family, 0))"), {"family": str(family)})
    return family


async def renew(session: AsyncSession, token: str) -> tuple[User, str]:
    """Swap a refresh token for the next one. Raises 401 if it is unknown, too old, or was used before."""
    async with session.begin():
        await _take_turns(session, token)
        row = await session.scalar(select(RefreshToken).where(RefreshToken.token_hash == _hash(token)))
        now = utcnow()
        stolen = row is not None and row.used_at is not None and (now - row.used_at).total_seconds() > GRACE_SECONDS
        if stolen:
            await session.execute(delete(RefreshToken).where(RefreshToken.family == row.family))
        elif row is not None and row.expires_at > now:
            user = await session.get_one(User, row.user_id)
            row.used_at = row.used_at or now
            return user, issue(session, user.id, row.family)
    if stolen:
        raise Unauthorized("This refresh token was used before, so everybody holding it is logged out", code="REFRESH_TOKEN_REUSED")
    raise Unauthorized("Unknown or expired refresh token: log in again", code="INVALID_REFRESH_TOKEN")


async def end(session: AsyncSession, token: str) -> None:
    """Log out: every token that follows from the same login is gone. Harmless if it is gone already."""
    async with session.begin():
        if family := await _take_turns(session, token):
            await session.execute(delete(RefreshToken).where(RefreshToken.family == family))


async def forget_old(session: AsyncSession) -> None:
    """Housekeeping, once an hour (dispatch/worker.py): tokens nobody can use any more, and idempotency keys after a week."""
    async with session.begin():
        await session.execute(text("DELETE FROM refresh_tokens WHERE expires_at < now()"))
        await session.execute(
            text(
                "DELETE FROM idempotency_keys WHERE ctid IN "
                "(SELECT ctid FROM idempotency_keys WHERE created_at < now() - interval '7 days' LIMIT 50000 FOR UPDATE SKIP LOCKED)"
            )
        )
