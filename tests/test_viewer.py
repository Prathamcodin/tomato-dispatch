"""A login that may look at everything and change nothing (VIEWER_EMAIL): for judges, or a screen on the wall."""

import logging
import uuid

import pytest
from sqlalchemy import text

from app.auth.router import ensure_admin, ensure_viewer
from app.core.config import settings
from app.core.db import session_factory
from app.core.security import create_token, decode_token
from app.main import app
from tests.helpers import actors, auth, place, ready_order, set_status, sql

VIEWER = {"email": "Judge@tomato.test", "password": "look-but-do-not-touch"}
ONLY_ASKS = "/api/support/ask"


@pytest.fixture
async def viewer(client, monkeypatch) -> dict:
    monkeypatch.setattr(settings, "viewer_email", VIEWER["email"])
    monkeypatch.setattr(settings, "viewer_password", VIEWER["password"])
    await ensure_viewer()
    r = await client.post("/api/auth/login", json=VIEWER)
    assert r.status_code == 200, r.text
    return {**r.json(), "token": r.json()["access_token"]}


def endpoints(*methods: str) -> list[tuple[str, str]]:
    """Every endpoint that needs a login, with an id that nobody has."""
    nobody = str(uuid.uuid4())
    paths = {path: path.replace("{", "\0").split("\0") for path in app.openapi()["paths"]}
    filled = {path: parts[0] + "".join(nobody + part.split("}", 1)[1] for part in parts[1:]) for path, parts in paths.items()}
    return [(method, filled[path]) for path, doors in app.openapi()["paths"].items() for method, door in doors.items() if "security" in door and method in methods]


async def test_it_sees_what_an_admin_sees(client, viewer):
    a = await actors(client)
    order = await place(client, a["customers"][0], a["restaurants"][0])
    assert viewer["role"] == "admin"
    assert [o["id"] for o in (await client.get("/api/orders", headers=auth(viewer))).json()["orders"]] == [order["id"]]
    overview = await client.get("/api/ops/overview", headers=auth(viewer))
    assert overview.status_code == 200 and "invariants" in overview.json()
    looks = [path for _, path in endpoints("get") if not path.endswith(("/stream", "/track"))]  # those two stay open
    assert len(looks) > 10
    for path in looks:
        assert (await client.get(path, headers=auth(viewer))).status_code not in (401, 403), path


async def test_it_changes_nothing_whatever_it_tries(client, viewer):
    changes = [(method, path) for method, path in endpoints("post", "put", "patch", "delete") if path != ONLY_ASKS]
    assert len(changes) >= 8
    for method, path in changes:
        r = await client.request(method, path, json={}, headers=auth(viewer))
        assert r.status_code == 403 and r.json()["error"]["code"] == "READ_ONLY", (method, path, r.text)
    a = await actors(client)
    order = await ready_order(client, a["customers"][0], a["restaurants"][0])
    assert (await set_status(client, order, viewer, "CANCELLED")).json()["error"]["code"] == "READ_ONLY"
    assert (await client.get(f"/api/orders/{order['id']}", headers=auth(viewer))).json()["status"] == "READY"
    asked = await client.post(ONLY_ASKS, json={"order_id": order["id"], "question": "Where is it?"}, headers=auth(viewer))
    assert asked.status_code == 200 and asked.json()["status"] == "READY"  # to ask support is to look


async def test_a_renewed_login_can_still_only_look(client, viewer, monkeypatch):
    renewed = (await client.post("/api/auth/refresh", json={"refresh_token": viewer["refresh_token"]})).json()
    assert decode_token(renewed["access_token"]).read_only
    monkeypatch.setattr(settings, "viewer_email", None)  # also when the settings are gone
    monkeypatch.setattr(settings, "viewer_password", None)
    again = (await client.post("/api/auth/refresh", json={"refresh_token": renewed["refresh_token"]})).json()
    assert decode_token(again["access_token"]).read_only
    assert (await client.post("/api/auth/login", json=VIEWER)).status_code == 401


async def test_only_its_own_password_lets_it_in(client, viewer, monkeypatch):
    for wrong in ("look", VIEWER["password"] + "x", " "):
        assert (await client.post("/api/auth/login", json={**VIEWER, "password": wrong})).status_code == 401
    monkeypatch.setattr(settings, "viewer_password", "another-one-now")
    assert (await client.post("/api/auth/login", json=VIEWER)).status_code == 401
    monkeypatch.setattr(settings, "viewer_email", "somebody.else@tomato.test")  # the settings have to name this very account
    assert (await client.post("/api/auth/login", json={**VIEWER, "password": "another-one-now"})).status_code == 401


async def test_the_admin_and_the_viewer_do_not_get_in_each_others_way(client, viewer, monkeypatch):
    monkeypatch.setattr(settings, "admin_email", "boss@tomato.test")
    monkeypatch.setattr(settings, "admin_password", "a-password-for-the-boss")
    for _ in range(2):  # and so at every start
        await ensure_admin()
        await ensure_viewer()
    boss = (await client.post("/api/auth/login", json={"email": "boss@tomato.test", "password": "a-password-for-the-boss"})).json()
    looks = (await client.post("/api/auth/login", json=VIEWER)).json()
    assert (decode_token(boss["access_token"]).read_only, decode_token(looks["access_token"]).read_only) == (False, True)
    assert await how_many_admins() == 2


async def how_many_admins() -> int:
    async with session_factory()() as session:
        return await session.scalar(text("SELECT count(*) FROM users WHERE role = 'admin'"))


async def test_somebody_elses_account_is_left_alone(client, monkeypatch, caplog):
    person = {"email": "asha@example.com", "password": "correct-horse-1", "name": "Asha", "role": "customer"}
    assert (await client.post("/api/auth/register", json=person)).status_code == 201
    monkeypatch.setattr(settings, "viewer_email", person["email"])
    monkeypatch.setattr(settings, "viewer_password", VIEWER["password"])
    with caplog.at_level(logging.ERROR):
        await ensure_viewer()
    assert "somebody else's account" in caplog.text
    assert (await client.post("/api/auth/login", json={"email": person["email"], "password": VIEWER["password"]})).status_code == 401
    assert (await client.post("/api/auth/login", json=person)).json()["role"] == "customer"


async def test_without_the_settings_there_is_no_such_account(client):
    await sql("DELETE FROM users")
    await ensure_viewer()
    assert await how_many_admins() == 0


def test_ordinary_tokens_are_as_they_were():
    assert decode_token(create_token(uuid.uuid4(), "admin")).read_only is False
