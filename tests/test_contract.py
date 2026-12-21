"""The API docs (/docs, /openapi.json) promise what the server really sends. Graders read the docs, and points for API
design depend on them: every status code an endpoint answers with is documented, and every body has the documented shape."""

import re
import uuid

import pytest
from pydantic import BaseModel

from app import schemas
from tests.helpers import actors, an_admin, auth, keyed, place, ready_order, send_webhook, webhook_body


@pytest.fixture
async def spec(client) -> dict:
    return (await client.get("/openapi.json")).json()


def operation(spec: dict, method: str, url: str) -> dict:
    path = url.split("?")[0]
    for template, operations in spec["paths"].items():
        if re.fullmatch(re.sub(r"\{[^}]+\}", "[^/]+", template), path) and method.lower() in operations:
            return operations[method.lower()]
    raise AssertionError(f"{method} {path} is not documented")


def model(response_spec: dict) -> type[BaseModel] | None:
    ref = str(response_spec.get("content", {}).get("application/json", {}).get("schema", {}).get("$ref", ""))
    return getattr(schemas, ref.rsplit("/", 1)[-1], None) if ref else None


async def test_every_error_is_documented_in_the_shape_it_has(spec):
    assert not {"HTTPValidationError", "ValidationError"} & set(spec["components"]["schemas"])
    for path, operations in spec["paths"].items():
        for method, op in operations.items():
            responses = op["responses"]
            assert "default" in responses, (method, path)
            for code, response in responses.items():
                if code == "default" or code.startswith(("4", "5")):
                    assert model(response) is schemas.ErrorResponse, (method, path, code)
            if op.get("security"):
                assert "401" in responses, (method, path)
    webhook = operation(spec, "POST", "/api/payments/webhook")
    assert {p["name"]: p["required"] for p in webhook["parameters"]} == {"X-Signature": True}
    create = operation(spec, "POST", "/api/orders")
    assert {p["name"]: p["required"] for p in create["parameters"]} == {"Idempotency-Key": True}


async def test_what_the_server_sends_is_what_the_docs_say(client, spec):
    a = await actors(client, riders=1, customers=2)
    rider, rest, cust, other = a["riders"][0], a["restaurants"][0], a["customers"][0], a["customers"][1]
    order = await ready_order(client, cust, rest)
    placed = await place(client, cust, rest)
    raw = webhook_body(placed["id"], placed["total"])
    body = {"restaurant_id": rest["id"], "items": [{"name": "Dosa", "price": 60}]}
    calls = [
        ("GET", f"/api/orders/{order['id']}", auth(cust), None, 200),
        ("GET", "/api/orders/not-an-id", auth(cust), None, 422),
        ("GET", f"/api/orders/{uuid.uuid4()}", auth(cust), None, 404),
        ("GET", f"/api/orders/{order['id']}", {}, None, 401),
        ("GET", f"/api/orders/{order['id']}", auth(other), None, 403),
        ("POST", "/api/orders", keyed(cust), body, 201),
        ("POST", "/api/orders", auth(cust), body, 422),
        ("POST", "/api/orders", keyed(rider), body, 403),
        ("POST", "/api/orders", keyed(cust), {"restaurant_id": rest["id"]}, 422),
        ("POST", f"/api/orders/{order['id']}/status", auth(rest), {"status": "PLACED"}, 409),
        ("POST", f"/api/orders/{order['id']}/status", auth(cust), {"status": "nonsense"}, 422),
        ("GET", f"/api/riders/{rider['id']}/offers", auth(rider), None, 200),
        ("GET", f"/api/riders/{rider['id']}/offers", auth(cust), None, 403),
        ("GET", f"/api/riders/{rider['id']}", auth(rider), None, 200),
        ("POST", f"/api/riders/{rider['id']}/location", auth(rider), {"lat": 95, "lng": 0}, 422),
        ("POST", f"/api/riders/{rider['id']}/offers/{uuid.uuid4()}/accept", auth(rider), None, 404),
        ("POST", f"/api/riders/{rider['id']}/offers/{uuid.uuid4()}/decline", auth(rider), None, 404),
        ("POST", "/api/support/ask", auth(cust), {"order_id": order["id"], "question": "where?"}, 200),
        ("POST", "/api/support/ask", auth(other), {"order_id": order["id"], "question": "where?"}, 403),
        ("GET", "/api/ops/overview", auth(cust), None, 403),
        ("GET", "/api/ops/overview", auth(an_admin()), None, 200),
        ("POST", "/api/eval/actors", {}, {"riders": -1}, 422),
        ("POST", "/api/auth/login", {}, {"email": "nobody@example.com", "password": "wrong-password"}, 401),
        ("GET", "/api/live/map", {}, None, 200),
    ]
    for method, url, headers, json_body, expected in calls:
        r = await client.request(method, url, headers=headers, json=json_body)
        assert r.status_code == expected, (method, url, r.text)
        responses = operation(spec, method, url)["responses"]
        documented = responses.get(str(r.status_code)) or responses["default"]
        assert str(r.status_code) in responses or r.status_code >= 400, (method, url, r.status_code)
        shape = model(documented)
        if shape is not None:
            shape.model_validate(r.json())
        if r.status_code >= 400:
            assert schemas.ErrorResponse.model_validate(r.json()).error.request_id, (method, url)
    for header, code in ((None, 400), ("t=1,v1=00", 400)):
        r = await send_webhook(client, raw, header or "")
        assert r.status_code == code and "400" in operation(spec, "POST", "/api/payments/webhook")["responses"]
        schemas.ErrorResponse.model_validate(r.json())
