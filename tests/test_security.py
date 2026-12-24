"""Who gets in, and with what: test hook, secrets, tokens, login limits."""

import asyncio
import time
import uuid
from types import SimpleNamespace

import jwt
import pytest
from pydantic import ValidationError

from app.core import ratelimit
from app.core.config import DEV_JWT_SECRET, Settings, settings
from app.core.errors import TooManyRequests, Unauthorized
from app.core.security import create_token, decode_token
from app.main import app
from tests.helpers import actors, an_admin, auth


async def test_the_test_hook_never_hands_out_admins(client):
    r = await client.post("/api/eval/actors", json={"admins": 3, "customers": 1})
    assert r.status_code == 200 and set(r.json()) == {"riders", "restaurants", "customers"}
    register = {"role": "admin", "name": "Eve", "email": "eve@example.com", "password": "secret-pass-1"}
    assert (await client.post("/api/auth/register", json=register)).status_code == 422
    for actor in ("customers", "restaurants", "riders"):
        token = (await actors(client, riders=1))[actor][0]
        assert (await client.get("/api/ops/overview", headers=auth(token))).status_code == 403
    assert (await client.get("/api/ops/overview", headers=auth(an_admin()))).status_code == 200


async def test_forged_and_expired_tokens_are_refused(client):
    claims = {"sub": str(uuid.uuid4()), "role": "admin", "iss": "tomato", "exp": int(time.time()) + 600}
    forged = [jwt.encode(claims, "x" * 40, algorithm="HS256"), jwt.encode(claims, None, algorithm="none"), "junk", ""]
    for token in forged:
        assert (await client.get("/api/ops/overview", headers={"Authorization": f"Bearer {token}"})).status_code == 401, token
    # A token that was valid a moment ago (and is therefore in the cache) still expires on time.
    short = create_token(uuid.uuid4(), "admin", ttl_seconds=2)
    assert decode_token(short).is_admin
    await asyncio.sleep(2.1)
    r = await client.get("/api/ops/overview", headers={"Authorization": f"Bearer {short}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "TOKEN_EXPIRED"


def test_the_clocks_of_two_servers_need_not_be_the_same(monkeypatch):
    """A token was "not valid yet" for a server whose clock was a moment behind the one that had given it out."""
    now = time.time()
    with monkeypatch.context() as elsewhere:
        elsewhere.setattr(time, "time", lambda: now + 20)
        ahead = create_token(uuid.uuid4(), "customer")
    assert decode_token(ahead).role == "customer"
    with pytest.raises(Unauthorized, match="expired"):  # but nobody gets more time than their token says
        decode_token(create_token(uuid.uuid4(), "customer", ttl_seconds=-1))


def test_production_refuses_to_start_with_a_published_secret():
    good = "a-private-value-that-nobody-else-has-1234"
    for secret in ("", DEV_JWT_SECRET, "change-me-to-a-long-random-string", "short"):
        with pytest.raises(ValidationError, match="JWT_SECRET"):
            Settings(_env_file=None, environment="production", jwt_secret=secret)
    with pytest.raises(ValidationError, match="ADMIN_PASSWORD"):
        Settings(_env_file=None, environment="production", jwt_secret=good, admin_email="a@b.co", admin_password="change-me")
    for password in (None, "change-me"):
        with pytest.raises(ValidationError, match="VIEWER_PASSWORD"):
            Settings(_env_file=None, environment="production", jwt_secret=good, admin_email=None, viewer_email="a@b.co", viewer_password=password)
    private = {"_env_file": None, "environment": "production", "jwt_secret": good, "admin_email": None}
    # Anybody can sign a payment with the graders' secret, so only a test deployment may use it.
    for secret in ("whsec_aiopen_r2_test", "", "short"):
        with pytest.raises(ValidationError, match="WEBHOOK_SECRET"):
            Settings(**private, eval_mode=False, webhook_secret=secret)
    assert Settings(**private, eval_mode=False, webhook_secret="whsec_" + good).jwt_secret == good
    assert Settings(**private, eval_mode=True).webhook_secret == "whsec_aiopen_r2_test"
    assert Settings.model_fields["environment"].default == "production"


@pytest.fixture
def clock(monkeypatch) -> SimpleNamespace:
    """The limiter's clock stands still until a test moves it. Limits refill all the time and checking a password is slow on
    purpose: on a busy machine, 25 logins took so long that a few were earned back, and the test failed."""
    clock = SimpleNamespace(now=float(int(time.time())))
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


async def _wrong_logins(client, n: int, email: str = "nobody{i}@example.com", real_ip: str = "198.51.100.7") -> list[int]:
    codes = []
    for i in range(n):  # the caller makes up X-Forwarded-For; X-Real-IP is what the host's edge says
        headers = {"X-Forwarded-For": f"203.0.113.{i}", "X-Real-IP": real_ip.format(i=i)}
        r = await client.post("/api/auth/login", json={"email": email.format(i=i), "password": "guess"}, headers=headers)
        codes.append(r.status_code)
    return codes


async def test_made_up_forwarding_headers_do_not_escape_the_login_limit(client, monkeypatch, clock):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    for header in ("", "X-Real-IP"):  # no proxy in front, and behind Railway's edge
        monkeypatch.setattr(settings, "client_ip_header", header)
        assert await _wrong_logins(client, 25) == [401] * 20 + [429] * 5, header
    monkeypatch.setattr(settings, "client_ip_header", "")  # without a proxy, a made-up X-Real-IP is worth nothing either
    assert await _wrong_logins(client, 3, real_ip="203.0.113.{i}") == [429] * 3
    clock.now += 4  # one more try every 3 s
    assert await _wrong_logins(client, 3, real_ip="203.0.113.{i}") == [401, 429, 429]


async def test_a_whole_ipv6_network_counts_as_one_caller(client, monkeypatch, clock):
    """Every home gets 2^64 addresses. Whoever took a new one for each guess was somebody new each time, and no limit held."""
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "client_ip_header", "X-Real-IP")
    assert await _wrong_logins(client, 25, real_ip="2001:db8:1:2:{i}::7") == [401] * 20 + [429] * 5
    assert await _wrong_logins(client, 1, real_ip="2001:db8:1:3::7") == [401]  # the network next door
    assert set(await _wrong_logins(client, 25, real_ip="::ffff:192.0.2.{i}")) == {401}  # IPv4 written as IPv6: 25 different people


async def test_every_door_without_a_login_has_a_limit(client, monkeypatch):
    async def none_left(*_, **__) -> None:
        raise TooManyRequests("none left")

    monkeypatch.setattr(ratelimit, "take_token", none_left)
    doors = [(m, path) for path, methods in app.openapi()["paths"].items() for m, door in methods.items() if "security" not in door]
    answers = {path: (await client.request(method, path)).status_code for method, path in doors}
    assert len(doors) > 5
    # The webhook wants a signature before it does anything, and the health checks have a connection of their own.
    assert {path for path, status in answers.items() if status != 429} == {"/api/payments/webhook", "/health", "/healthz", "/readyz"}


async def test_guessing_one_account_from_many_addresses_is_limited(client, monkeypatch, clock):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "client_ip_header", "X-Real-IP")
    assert await _wrong_logins(client, 33, email="asha@example.com", real_ip="192.0.2.{i}") == [401] * 30 + [429] * 3
    assert await _wrong_logins(client, 1, email="ravi@example.com", real_ip="192.0.2.99") == [401]  # others can still log in


async def test_the_hosts_edge_is_recognised_and_redirects_stay_on_https(client, monkeypatch):
    for variable, header in (("RAILWAY_PROJECT_ID", "X-Real-IP"), ("RENDER", "CF-Connecting-IP")):
        with monkeypatch.context() as host:
            host.setenv(variable, "x")
            assert Settings(_env_file=None, environment="test").client_ip_header == header
    assert Settings(_env_file=None, environment="test").client_ip_header == ""
    monkeypatch.setattr(settings, "client_ip_header", "X-Real-IP")
    moved = await client.post("/api/orders/", headers={"X-Forwarded-Proto": "https"})  # note the last slash
    assert moved.status_code == 307 and moved.headers["Location"].startswith("https://")
