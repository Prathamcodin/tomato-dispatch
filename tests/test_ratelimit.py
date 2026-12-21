from app.core.config import settings
from tests.helpers import actors, auth


async def test_location_pings_are_rate_limited_per_rider(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    a = await actors(client, riders=2)
    flooder, calm = a["riders"]
    codes = []
    for _ in range(70):
        r = await client.post(f"/api/riders/{flooder['id']}/location", json={"lat": 12.97, "lng": 77.59}, headers=auth(flooder))
        codes.append(r.status_code)
        if r.status_code == 429:
            limited = r
    assert codes[:50] == [200] * 50 and 429 in codes
    assert limited.json()["error"]["code"] == "RATE_LIMITED" and int(limited.headers["Retry-After"]) >= 1
    # The limit is per rider: someone else is not affected.
    ok = await client.post(f"/api/riders/{calm['id']}/location", json={"lat": 12.97, "lng": 77.59}, headers=auth(calm))
    assert ok.status_code == 200 and ok.headers["X-RateLimit-Limit"] == "50"


async def test_login_is_rate_limited_per_ip(client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    codes = [
        (await client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "guess"})).status_code
        for _ in range(12)
    ]
    assert codes[:10] == [401] * 10 and codes[-1] == 429
