"""Accounts, passwords and JWT tokens."""
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID

import jwt
from fastapi import APIRouter, Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from app.config import settings
from app.db import pool
from app.errors import AppError
from app.redis_client import check_rate_limit

router = APIRouter(prefix="/api/auth", tags=["auth"])

TOKEN_HOURS = 24
DEFAULT_RIDER_CAPACITY = 2
# Every new restaurant starts with this menu. Prices live on the server.
DEFAULT_MENU = {"Margherita Pizza": 299, "Paneer Tikka": 249, "Veg Biryani": 199}

# Redis GEO cannot store latitudes beyond 85 degrees.
Lat = Annotated[float, Field(ge=-85, le=85)]
Lng = Annotated[float, Field(ge=-180, le=180)]


class Location(BaseModel):
    lat: Lat
    lng: Lng


class User(BaseModel):
    """Who is calling, taken from the token."""

    id: UUID
    role: str


# ---------- passwords ----------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)  # random, so equal passwords look different
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"{salt.hex()}${digest.hex()}"


def password_matches(password: str, stored: str) -> bool:
    salt, digest = stored.split("$")
    attempt = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
    return hmac.compare_digest(attempt.hex(), digest)


# ---------- tokens ----------

def create_token(user_id: UUID, role: str) -> str:
    expires = datetime.now(timezone.utc) + timedelta(hours=TOKEN_HOURS)
    claims = {"sub": str(user_id), "role": role, "exp": expires}
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256")


bearer = HTTPBearer(auto_error=False)  # adds the Authorize button in /docs


def current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> User:
    """Reads the token. Any endpoint that depends on this requires a login."""
    if credentials is None:
        raise AppError(401, "unauthorized", "Missing bearer token")
    try:
        # algorithms is fixed here, so a token cannot choose its own algorithm.
        claims = jwt.decode(
            credentials.credentials,
            settings.jwt_secret,
            algorithms=["HS256"],
            options={"require": ["exp", "sub", "role"]},
        )
        user = User(id=claims["sub"], role=claims["role"])
    except (jwt.InvalidTokenError, ValueError):
        raise AppError(401, "unauthorized", "Invalid or expired token")
    check_rate_limit(f"user:{user.id}", settings.rate_limit_per_minute)
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def require_role(user: User, role: str) -> None:
    if user.role != role:
        raise AppError(403, "forbidden", f"Only a {role} can do this")


# ---------- accounts ----------

def create_user(conn, role, name, email=None, password=None, location=None,
                capacity=DEFAULT_RIDER_CAPACITY) -> UUID:
    """Adds a user, plus the extra row that restaurants and riders need."""
    row = conn.execute(
        "INSERT INTO users (role, name, email, password_hash) VALUES (%s, %s, %s, %s)"
        " ON CONFLICT (email) DO NOTHING RETURNING id",
        (role, name, email, hash_password(password) if password else None),
    ).fetchone()
    if row is None:
        raise AppError(409, "email_taken", "This email is already registered")
    user_id = row["id"]
    if role == "restaurant":
        conn.execute(
            "INSERT INTO restaurants (id, lat, lng) VALUES (%s, %s, %s)",
            (user_id, location.lat, location.lng),
        )
        for item, price in DEFAULT_MENU.items():
            conn.execute(
                "INSERT INTO menu_items (restaurant_id, name, price) VALUES (%s, %s, %s)",
                (user_id, item, price),
            )
    if role == "rider":
        conn.execute("INSERT INTO riders (id, capacity) VALUES (%s, %s)", (user_id, capacity))
    return user_id


Email = Annotated[str, Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=200)]


class RegisterBody(BaseModel):
    role: Literal["customer", "restaurant", "rider"]  # admins cannot sign up
    name: str = Field(min_length=1, max_length=100)
    email: Email
    password: str = Field(min_length=8, max_length=200)
    location: Location | None = None  # required for restaurants


class LoginBody(BaseModel):
    email: Email
    password: str = Field(max_length=200)


@router.post("/register", status_code=201)
def register(body: RegisterBody):
    if body.role == "restaurant" and body.location is None:
        raise AppError(422, "validation_error", "A restaurant needs a location")
    with pool.connection() as conn:
        user_id = create_user(
            conn, body.role, body.name, body.email.lower(), body.password, body.location
        )
    return {"id": user_id, "role": body.role, "token": create_token(user_id, body.role)}


@router.post("/login")
def login(body: LoginBody):
    email = body.email.lower()
    check_rate_limit(f"login:{email}", 10)  # slows down password guessing
    with pool.connection() as conn:
        user = conn.execute(
            "SELECT id, role, password_hash FROM users WHERE email = %s", (email,)
        ).fetchone()
    # The same answer for "no such user" and "wrong password".
    if user is None or not password_matches(body.password, user["password_hash"]):
        raise AppError(401, "bad_credentials", "Wrong email or password")
    return {"id": user["id"], "role": user["role"], "token": create_token(user["id"], user["role"])}
