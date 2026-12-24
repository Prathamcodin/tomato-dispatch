"""Staying logged in without a password, and logging out."""

import asyncio
import uuid

import pytest
from sqlalchemy import text

from app.auth import sessions
from app.auth.router import ensure_admin
from app.core.config import settings
from app.core.db import session_factory
from tests.helpers import actors, place, sql

PERSON = {"email": "asha@example.com", "password": "correct-horse-1", "name": "Asha", "role": "customer"}


async def sign_up(client) -> dict:
    r = await client.post("/api/auth/register", json=PERSON)
    assert r.status_code == 201, r.text
    return r.json()


async def refresh(client, token: str):
    return await client.post("/api/auth/refresh", json={"refresh_token": token})


async def works(client, access_token: str) -> bool:
    return (await client.get("/api/auth/me", headers={"Authorization": f"Bearer {access_token}"})).status_code == 200


async def time_passes(seconds: int) -> None:
    await sql("UPDATE refresh_tokens SET used_at = used_at - make_interval(secs => :s), expires_at = expires_at - make_interval(secs => :s)", s=seconds)


async def test_a_login_can_be_renewed_again_and_again(client):
    first = await sign_up(client)
    assert first["expires_in"] == settings.jwt_ttl_seconds
    token = first["refresh_token"]
    for _ in range(3):
        r = await refresh(client, token)
        assert r.status_code == 200 and r.json()["refresh_token"] != token and r.json()["user_id"] == first["user_id"]
        assert await works(client, r.json()["access_token"])
        token = r.json()["refresh_token"]
        await time_passes(3600)


async def test_a_copied_token_ends_the_whole_login_but_no_other(client):
    stolen = (await sign_up(client))["refresh_token"]
    other_device = (await client.post("/api/auth/login", json=PERSON)).json()["refresh_token"]
    owners = (await refresh(client, stolen)).json()["refresh_token"]
    await time_passes(sessions.GRACE_SECONDS + 1)
    r = await refresh(client, stolen)
    assert (r.status_code, r.json()["error"]["code"]) == (401, "REFRESH_TOKEN_REUSED")
    assert (await refresh(client, owners)).status_code == 401
    assert (await refresh(client, other_device)).status_code == 200


async def test_a_phone_that_lost_the_answer_may_ask_again(client):
    token = (await sign_up(client))["refresh_token"]
    answers = await asyncio.gather(*(refresh(client, token) for _ in range(5)))
    assert [r.status_code for r in answers] == [200] * 5
    assert len({r.json()["refresh_token"] for r in answers}) == 5
    await time_passes(sessions.GRACE_SECONDS + 1)  # repeating does not make the half minute longer
    assert (await refresh(client, token)).json()["error"]["code"] == "REFRESH_TOKEN_REUSED"


async def test_logging_out_ends_it_and_can_be_repeated(client):
    first = (await sign_up(client))["refresh_token"]
    second = (await refresh(client, first)).json()["refresh_token"]
    for _ in range(2):
        assert (await client.post("/api/auth/logout", json={"refresh_token": second})).status_code == 204
    for token in (first, second, "never-was-a-token-at-all"):
        assert (await refresh(client, token)).json()["error"]["code"] == "INVALID_REFRESH_TOKEN"


async def waiting_for_a_lock(how_many: int) -> None:
    async with session_factory()() as s:
        for _ in range(200):
            found = await s.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"))
            if found >= how_many:
                return
            await s.rollback()  # the view stands still within a transaction
            await asyncio.sleep(0.02)
    raise AssertionError(f"{found} instead of {how_many} are waiting")


@pytest.mark.parametrize("ended_by", ["logging out", "a copied token"])
async def test_a_renewal_under_way_does_not_outlive_the_end_of_its_login(client, ended_by):
    me = await sign_up(client)
    first = me["refresh_token"]
    second = (await refresh(client, first)).json()["refresh_token"]
    await time_passes(sessions.GRACE_SECONDS + 1)
    async with session_factory()() as s, s.begin():
        # A new token refers to its user, so with that row locked the renewal stops just before its commit.
        await s.execute(text("SELECT 1 FROM users WHERE id = :id FOR UPDATE"), {"id": me["user_id"]})
        renewal = asyncio.create_task(refresh(client, second))
        await waiting_for_a_lock(1)
        end = client.post("/api/auth/logout", json={"refresh_token": second}) if ended_by == "logging out" else refresh(client, first)
        end = asyncio.create_task(end)
        await waiting_for_a_lock(2)
    third = (await renewal).json()["refresh_token"]
    assert (await end).status_code == (204 if ended_by == "logging out" else 401)
    assert (await refresh(client, third)).status_code == 401


async def test_old_tokens_and_keys_go_and_the_others_stay(client):
    token = (await sign_up(client))["refresh_token"]
    a = await actors(client)
    old, new = str(uuid.uuid4()), str(uuid.uuid4())
    for key in (old, new):
        await place(client, a["customers"][0], a["restaurants"][0], key=key)
    await sql("UPDATE idempotency_keys SET created_at = now() - interval '8 days' WHERE key = :k", k=old)
    async with session_factory()() as s:
        await sessions.forget_old(s)
        assert list(await s.scalars(text("SELECT key FROM idempotency_keys"))) == [new]
    token = (await refresh(client, token)).json()["refresh_token"]
    await time_passes(settings.refresh_ttl_days * 86400)
    assert (await refresh(client, token)).json()["error"]["code"] == "INVALID_REFRESH_TOKEN"


async def test_the_database_never_holds_the_token_itself(client):
    token = (await sign_up(client))["refresh_token"]
    async with session_factory()() as s:
        rows = (await s.execute(text("SELECT * FROM refresh_tokens"))).all()
    assert rows and token not in str(rows)


# ---------- the admin account, which comes from the server's settings


async def admin_is(monkeypatch, email: str, password: str) -> None:
    """The app starts with these settings."""
    monkeypatch.setattr(settings, "admin_email", email)
    monkeypatch.setattr(settings, "admin_password", password)
    await ensure_admin()


async def log_in(client, email: str, password: str):
    return await client.post("/api/auth/login", json={"email": email, "password": password})


async def test_a_new_admin_password_logs_out_whoever_knew_the_old_one(client, monkeypatch):
    await admin_is(monkeypatch, "Boss@example.com", "first-password")
    thief = (await log_in(client, "boss@example.com", "first-password")).json()
    assert thief["role"] == "admin"
    await admin_is(monkeypatch, "Boss@example.com", "first-password")  # a restart changes nothing
    thief = (await refresh(client, thief["refresh_token"])).json()
    await admin_is(monkeypatch, "Boss@example.com", "second-password")
    assert (await refresh(client, thief["refresh_token"])).status_code == 401
    assert (await log_in(client, "boss@example.com", "first-password")).status_code == 401
    assert (await log_in(client, "boss@example.com", "second-password")).json()["role"] == "admin"


async def test_there_is_only_the_admin_that_the_settings_name(client, monkeypatch):
    await admin_is(monkeypatch, "old@example.com", "old-password")
    before = (await log_in(client, "old@example.com", "old-password")).json()
    customer = await sign_up(client)
    await admin_is(monkeypatch, "new@example.com", "new-password")
    assert (await log_in(client, "old@example.com", "old-password")).status_code == 401
    assert (await refresh(client, before["refresh_token"])).status_code == 401
    assert (await log_in(client, "new@example.com", "new-password")).json()["role"] == "admin"
    assert (await refresh(client, customer["refresh_token"])).status_code == 200
    await admin_is(monkeypatch, "old@example.com", "old-password")  # and back again
    assert (await log_in(client, "old@example.com", "old-password")).json()["role"] == "admin"
    assert (await log_in(client, "new@example.com", "new-password")).status_code == 401


@pytest.mark.parametrize(("email", "password"), [(None, None), ("new@example.com", None), (None, "new-password"), ("", "")])
async def test_half_an_admin_in_the_settings_changes_nothing(client, monkeypatch, email, password):
    await admin_is(monkeypatch, "boss@example.com", "first-password")
    await admin_is(monkeypatch, email, password)
    assert (await log_in(client, "boss@example.com", "first-password")).json()["role"] == "admin"  # and nobody is locked out
    async with session_factory()() as s:
        assert (await s.scalars(text("SELECT email FROM users WHERE role = 'admin'"))).all() == ["boss@example.com"]


async def test_an_admin_address_that_belongs_to_a_customer_is_reported(client, monkeypatch, caplog):
    """The unique index refuses the second account, and that was taken for another process being faster: no admin, and not a word."""
    await admin_is(monkeypatch, "boss@example.com", "the-password")
    await sign_up(client)
    await admin_is(monkeypatch, PERSON["email"], "another-password")
    assert "ADMIN_EMAIL" in caplog.text and "customer" in caplog.text
    assert (await log_in(client, PERSON["email"], PERSON["password"])).json()["role"] == "customer"
    assert (await log_in(client, "boss@example.com", "the-password")).json()["role"] == "admin"  # still the only one there is


async def test_processes_that_start_together_agree_on_the_admin(client, monkeypatch, caplog):
    for password in ("first-password", "second-password"):
        monkeypatch.setattr(settings, "admin_email", "boss@example.com")
        monkeypatch.setattr(settings, "admin_password", password)
        await asyncio.gather(*(ensure_admin() for _ in range(4)))
        assert (await log_in(client, "boss@example.com", password)).json()["role"] == "admin"
    assert "ADMIN_EMAIL" not in caplog.text
