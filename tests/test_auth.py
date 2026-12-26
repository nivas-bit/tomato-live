import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest

from app import seed
from app.config import settings
from tests.helpers import auth


def register(client, **changes):
    body = {
        "role": "customer", "name": "Asha", "password": "correct-horse",
        "email": f"{uuid.uuid4()}@example.com", **changes,
    }
    return body, client.post("/api/auth/register", json=body)


def test_register_and_login(client):
    body, response = register(client)
    assert response.status_code == 201
    login = client.post("/api/auth/login", json={"email": body["email"], "password": body["password"]})
    assert login.status_code == 200
    assert login.json()["id"] == response.json()["id"]


def test_wrong_password_is_rejected(client):
    body, _ = register(client)
    response = client.post("/api/auth/login", json={"email": body["email"], "password": "wrong"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "bad_credentials"


def test_password_guessing_is_slowed_down(client):
    login = {"email": f"{uuid.uuid4()}@example.com", "password": "guess"}
    codes = [client.post("/api/auth/login", json=login).status_code for _ in range(22)]
    assert codes[0] == 401 and 429 in codes


def test_email_can_be_used_once(client):
    body, _ = register(client)
    assert register(client, email=body["email"])[1].status_code == 409


def test_nobody_can_register_as_admin(client):
    assert register(client, role="admin")[1].status_code == 422


def test_restaurant_needs_a_location(client):
    assert register(client, role="restaurant")[1].status_code == 422
    location = {"lat": 12.9, "lng": 77.5}
    assert register(client, role="restaurant", location=location)[1].status_code == 201


def forged_tokens():
    claims = {"sub": str(uuid.uuid4()), "role": "admin"}
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    earlier = datetime.now(timezone.utc) - timedelta(hours=1)
    return {
        "garbage": "abc",
        "wrong secret": jwt.encode({**claims, "exp": later}, "x" * 32, algorithm="HS256"),
        "no algorithm": jwt.encode({**claims, "exp": later}, None, algorithm="none"),
        "expired": jwt.encode({**claims, "exp": earlier}, settings.jwt_secret, algorithm="HS256"),
        "no expiry": jwt.encode(claims, settings.jwt_secret, algorithm="HS256"),
    }


@pytest.mark.parametrize("kind", forged_tokens())
def test_bad_tokens_are_rejected(client, kind):
    headers = {"Authorization": f"Bearer {forged_tokens()[kind]}"}
    response = client.get(f"/api/orders/{uuid.uuid4()}", headers=headers)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


def test_missing_token_is_rejected(client):
    assert client.get(f"/api/orders/{uuid.uuid4()}").status_code == 401


def test_eval_actors_shape(client):
    response = client.post("/api/eval/actors", json={
        "riders": 2, "restaurants": 1, "customers": 3,
        "near": {"lat": 1, "lng": 2}, "rider_capacity": 4,
    })
    data = response.json()
    assert [len(data[key]) for key in ("riders", "restaurants", "customers")] == [2, 1, 3]
    assert set(data["riders"][0]) == {"id", "token", "capacity"}
    assert data["riders"][0]["capacity"] == 4
    assert set(data["restaurants"][0]) == set(data["customers"][0]) == {"id", "token"}


def test_eval_actors_can_be_switched_off(client, monkeypatch):
    monkeypatch.setattr(settings, "eval_actors_enabled", False)
    assert client.post("/api/eval/actors", json={"riders": 1}).status_code == 404


def test_demo_accounts_can_log_in_and_seeding_twice_is_safe(client, monkeypatch):
    monkeypatch.setattr(settings, "demo_password", "first-password")
    seed.seed()
    monkeypatch.setattr(settings, "demo_password", "second-password")
    seed.seed()
    for role in ("customer", "restaurant", "rider", "admin"):
        login = {"email": f"{role}@tomato.test", "password": "second-password"}
        response = client.post("/api/auth/login", json=login)
        assert response.status_code == 200 and response.json()["role"] == role


def test_rate_limit(client, world, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 5)
    codes = [
        client.get(f"/api/orders/{uuid.uuid4()}", headers=auth(world.customer)).status_code
        for _ in range(12)  # more than two minutes' worth, in case the minute turns
    ]
    assert codes[0] == 404 and 429 in codes
