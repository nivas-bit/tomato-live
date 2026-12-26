"""Creates test users in bulk for the automated tests. Only when enabled."""
import random
import time

from fastapi import APIRouter
from pydantic import BaseModel, Field

from app.auth import Location, create_token, create_user
from app.config import settings
from app.db import pool
from app.errors import AppError
from app.riders import save_locations

router = APIRouter(prefix="/api/eval", tags=["eval"])


class ActorsBody(BaseModel):
    riders: int = Field(default=0, ge=0, le=500)
    restaurants: int = Field(default=0, ge=0, le=500)
    customers: int = Field(default=0, ge=0, le=500)
    near: Location = Location(lat=12.9716, lng=77.5946)
    rider_capacity: int = Field(default=2, ge=1, le=100)


def close_to(near: Location) -> Location:
    """A random point within roughly 500 metres."""
    return Location(
        lat=max(-85, min(85, near.lat + random.uniform(-0.003, 0.003))),
        lng=max(-180, min(180, near.lng + random.uniform(-0.003, 0.003))),
    )


@router.post("/actors")
def create_actors(body: ActorsBody):
    if not settings.eval_actors_enabled:
        raise AppError(404, "not_found", "Not Found")

    result = {"riders": [], "restaurants": [], "customers": []}
    with pool.connection() as conn:
        for group, role, count in (
            ("riders", "rider", body.riders),
            ("restaurants", "restaurant", body.restaurants),
            ("customers", "customer", body.customers),
        ):
            for number in range(count):
                user_id = create_user(
                    conn, role, f"Test {role} {number + 1}",
                    location=body.near, capacity=body.rider_capacity,
                )
                actor = {"id": user_id, "token": create_token(user_id, role)}
                if role == "rider":
                    actor["capacity"] = body.rider_capacity
                result[group].append(actor)

    # Riders start online near the given point, as if they had just pinged.
    save_locations({str(r["id"]): close_to(body.near) for r in result["riders"]}, time.time())
    return result
