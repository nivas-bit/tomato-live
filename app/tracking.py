"""Live order tracking with server-sent events (SSE)."""
import asyncio
import json
import logging
import math
import time
from collections import defaultdict
from uuid import UUID

import redis
import redis.asyncio
from fastapi import APIRouter
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from app.auth import CurrentUser
from app.config import settings
from app.db import pool
from app.orders import ORDER_QUERY, load_order
from app.redis_client import RIDER_LAST_SEEN_KEY, RIDER_LOCATIONS_KEY, redis_client

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["tracking"])

KEEP_ALIVE_SECONDS = 15
FINAL_STATUSES = ("DELIVERED", "CANCELLED")


# ---------- distance and ETA ----------

def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Straight-line distance over the globe between two (lat, lng) points."""
    lat1, lng1, lat2, lng2 = map(math.radians, (*a, *b))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    )
    return 2 * 6371 * math.asin(math.sqrt(h))


def rider_location(rider_id: UUID) -> dict | None:
    """Last known position. online is False after 60 silent seconds."""
    position = redis_client.geopos(RIDER_LOCATIONS_KEY, str(rider_id))[0]
    last_seen = redis_client.zscore(RIDER_LAST_SEEN_KEY, str(rider_id))
    if position is None or last_seen is None:
        return None
    lng, lat = position  # Redis stores longitude first
    return {
        "lat": round(lat, 6),
        "lng": round(lng, 6),
        "online": time.time() - last_seen <= settings.rider_offline_seconds,
    }


def eta_seconds(order: dict, rider: dict | None) -> int | None:
    """Time for the rider's remaining trip. Unknown until there is a rider."""
    if rider is None or order["status"] not in ("READY", "PICKED_UP"):
        return None
    here = (rider["lat"], rider["lng"])
    pickup = (order["pickup_lat"], order["pickup_lng"])
    dropoff = (order["dropoff_lat"], order["dropoff_lng"])
    if order["status"] == "READY":  # first to the restaurant, then to the customer
        km = haversine_km(here, pickup) + haversine_km(pickup, dropoff)
    else:
        km = haversine_km(here, dropoff)
    return round(km / settings.rider_speed_kmh * 3600)


def snapshot(order: dict) -> dict:
    rider = None
    if order["rider_id"] and order["status"] not in FINAL_STATUSES:
        rider = rider_location(order["rider_id"])
    return {
        "order_id": str(order["id"]),
        "status": order["status"],
        "rider_id": str(order["rider_id"]) if order["rider_id"] else None,
        "rider_location": rider,
        "eta_seconds": eta_seconds(order, rider),
    }


def read_snapshot(order_id: UUID) -> dict:
    with pool.connection() as conn:
        order = conn.execute(ORDER_QUERY, (order_id,)).fetchone()
    return snapshot(order)


# ---------- the live stream ----------

class Hub:
    """One Redis subscription for the whole web process, shared by all viewers.

    Each viewer has an asyncio.Event ("something changed, look again") that
    is registered under the channels it cares about.
    """

    def __init__(self):
        self.listeners = defaultdict(set)  # channel -> events

    def add(self, channel: str, event: asyncio.Event) -> None:
        self.listeners[channel].add(event)

    def remove(self, channel: str, event: asyncio.Event) -> None:
        self.listeners[channel].discard(event)
        if not self.listeners[channel]:
            del self.listeners[channel]

    async def run(self) -> None:
        """Runs in the background from startup to shutdown."""
        while True:
            try:
                async with redis.asyncio.Redis.from_url(
                    settings.redis_url, decode_responses=True
                ) as client, client.pubsub() as pubsub:
                    await pubsub.psubscribe("order:*", "rider:*")
                    async for message in pubsub.listen():
                        if message["type"] == "pmessage":
                            for event in self.listeners.get(message["channel"], ()):
                                event.set()
            except (redis.RedisError, OSError) as exc:
                log.warning("Tracking lost Redis, reconnecting: %s", exc)
                await asyncio.sleep(1)


hub = Hub()


async def event_stream(order_id: UUID):
    changed = asyncio.Event()
    channels = {f"order:{order_id}"}
    hub.add(f"order:{order_id}", changed)
    last_sent = None
    try:
        while True:
            # Clear before reading: a change during the read wakes us again.
            changed.clear()
            # The database client is blocking, so it runs in a thread.
            try:
                current = await run_in_threadpool(read_snapshot, order_id)
            except redis.RedisError:
                current = last_sent  # keep the stream open; try again later
            if current != last_sent:
                yield f"event: update\ndata: {json.dumps(current)}\n\n"
                last_sent = current
            else:
                yield ": keep-alive\n\n"  # a comment; clients ignore it
            if current and current["status"] in FINAL_STATUSES:
                return
            if current and current["rider_id"]:
                rider_channel = f"rider:{current['rider_id']}"
                if rider_channel not in channels:
                    channels.add(rider_channel)
                    hub.add(rider_channel, changed)
            try:
                await asyncio.wait_for(changed.wait(), KEEP_ALIVE_SECONDS)
            except TimeoutError:
                pass  # look anyway, in case a message was lost
    finally:  # the viewer left, or the order is finished
        for channel in channels:
            hub.remove(channel, changed)


@router.get(
    "/orders/{order_id}/track",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
def track_order(order_id: UUID, user: CurrentUser):
    """Sends an "update" event now and after every change, until the order ends."""
    load_order(user, order_id)  # 404 or 403 before the stream starts
    return StreamingResponse(
        event_stream(order_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
