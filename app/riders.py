"""What the rider app calls: send location, list offers, accept an offer."""
import time
from uuid import UUID

from fastapi import APIRouter

from app.auth import CurrentUser, Location, User, require_role
from app.db import pool
from app.dispatch import accept_offer
from app.errors import AppError
from app.redis_client import RIDER_LAST_SEEN_KEY, RIDER_LOCATIONS_KEY, notify, redis_client

router = APIRouter(prefix="/api/riders/{rider_id}", tags=["riders"])


def require_self(user: User, rider_id: UUID) -> None:
    require_role(user, "rider")
    if user.id != rider_id:
        raise AppError(403, "forbidden", "Riders can only act for themselves")


def save_locations(locations: dict[str, Location], now: float) -> None:
    """Overwrites each rider's position in Redis. Nothing goes to PostgreSQL."""
    if not locations:
        return
    points = [value for rider, at in locations.items() for value in (at.lng, at.lat, rider)]
    pipe = redis_client.pipeline()  # both writes in one round trip
    pipe.geoadd(RIDER_LOCATIONS_KEY, points)
    pipe.zadd(RIDER_LAST_SEEN_KEY, {rider: now for rider in locations})
    pipe.execute()


@router.post("/location")
def update_location(rider_id: UUID, body: Location, user: CurrentUser):
    require_self(user, rider_id)
    save_locations({str(rider_id): body}, time.time())
    notify(f"rider:{rider_id}")
    return {"status": "ok"}


@router.get("/offers")
def list_offers(rider_id: UUID, user: CurrentUser):
    require_self(user, rider_id)
    with pool.connection() as conn:
        offers = conn.execute(
            "SELECT id AS offer_id, order_id FROM offers"
            " WHERE rider_id = %s AND status = 'pending' AND expires_at > now()"
            " ORDER BY created_at",
            (rider_id,),
        ).fetchall()
    return {"offers": offers}


@router.post("/offers/{offer_id}/accept")
def accept(rider_id: UUID, offer_id: UUID, user: CurrentUser):
    require_self(user, rider_id)
    order_id = accept_offer(rider_id, offer_id)
    return {"status": "accepted", "offer_id": offer_id, "order_id": order_id, "rider_id": rider_id}
