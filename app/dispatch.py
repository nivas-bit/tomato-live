"""Finds a rider for every READY order.

There is one kind of job: "look at order X and do whatever it needs now".
Jobs wait in a Redis sorted set, scored by the time they are due. Running a
job twice is harmless, because process_order always starts by locking the
order and reading its real state from PostgreSQL.
"""
import logging
import time
from uuid import UUID

import redis
from psycopg.rows import scalar_row

from app.config import settings
from app.db import pool
from app.errors import AppError
from app.redis_client import (
    DISPATCH_QUEUE_KEY,
    RIDER_LAST_SEEN_KEY,
    RIDER_LOCATIONS_KEY,
    notify,
    redis_client,
)

log = logging.getLogger(__name__)


# ---------- the queue ----------

def enqueue(order_id: UUID | str, delay_seconds: float = 0) -> None:
    """Schedule a look at this order. lt=True keeps the earlier time if the
    order is already in the queue."""
    try:
        due = time.time() + delay_seconds
        redis_client.zadd(DISPATCH_QUEUE_KEY, {str(order_id): due}, lt=True)
    except redis.RedisError as exc:
        # The order is safe in PostgreSQL; the sweeper will queue it again.
        log.warning("Could not queue order %s: %s", order_id, exc)


def run_due_jobs() -> None:
    """Called by the worker several times per second."""
    due = redis_client.zrange(
        DISPATCH_QUEUE_KEY, "-inf", time.time(), byscore=True, offset=0, num=50
    )
    for order_id in due:
        if not redis_client.zrem(DISPATCH_QUEUE_KEY, order_id):
            continue  # another worker took this job first
        try:
            next_check = process_order(order_id)
        except Exception:
            # One bad job must not stop the others; the sweeper retries it.
            log.exception("Dispatch failed for order %s", order_id)
            continue
        if next_check is not None:
            enqueue(order_id, next_check)


def sweep() -> None:
    """Puts back orders whose job was lost, for example in a crash."""
    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT id FROM orders WHERE status = 'READY' AND rider_id IS NULL"
            " AND ready_at > now() - make_interval(mins => %s)",
            (settings.dispatch_give_up_minutes,),
        ).fetchall()
    if rows:
        now = time.time()
        # nx=True leaves orders that are already queued untouched.
        redis_client.zadd(DISPATCH_QUEUE_KEY, {str(row["id"]): now for row in rows}, nx=True)


# ---------- offering ----------

def process_order(order_id: UUID | str) -> float | None:
    """Moves one order forward. Returns the seconds until the next look, or
    None when this order needs no more dispatching."""
    with pool.connection() as conn:
        # Every change to an order locks its row first. So this waits for an
        # accept in progress, and an accept waits for this.
        order = conn.execute(
            "SELECT o.id, o.status, o.rider_id, r.lat, r.lng,"
            " o.ready_at < now() - make_interval(mins => %s) AS too_old"
            " FROM orders o JOIN restaurants r ON r.id = o.restaurant_id"
            " WHERE o.id = %s FOR UPDATE OF o",
            (settings.dispatch_give_up_minutes, order_id),
        ).fetchone()
        if order is None or order["status"] != "READY" or order["rider_id"]:
            return None

        offer = conn.execute(
            "SELECT f.id, r.active_orders >= r.capacity AS rider_full,"
            " extract(epoch FROM f.expires_at - clock_timestamp())::float AS seconds_left"
            " FROM offers f JOIN riders r ON r.id = f.rider_id"
            " WHERE f.order_id = %s AND f.status = 'pending'",
            (order_id,),
        ).fetchone()
        if offer:
            if offer["seconds_left"] > 0 and not offer["rider_full"]:
                return offer["seconds_left"]  # the rider may still accept
            conn.execute("UPDATE offers SET status = 'expired' WHERE id = %s", (offer["id"],))

        if order["too_old"]:
            return None  # stays visible to ops as NO_RIDER_AVAILABLE

        rider_id = find_rider(conn, order)
        if rider_id is None:
            return settings.dispatch_retry_seconds
        conn.execute(
            "INSERT INTO offers (order_id, rider_id, expires_at)"
            " VALUES (%s, %s, clock_timestamp() + make_interval(secs => %s))",
            (order_id, rider_id, settings.offer_seconds),
        )
        return settings.offer_seconds


def online_riders_nearby(lat: float, lng: float) -> list[str]:
    """Rider ids within the radius, nearest first, without silent riders."""
    nearby = redis_client.geosearch(
        RIDER_LOCATIONS_KEY,
        longitude=lng, latitude=lat,
        radius=settings.dispatch_radius_km, unit="km", sort="ASC",
    )
    if not nearby:
        return []
    last_seen = redis_client.zmscore(RIDER_LAST_SEEN_KEY, nearby)
    cutoff = time.time() - settings.rider_offline_seconds
    return [rider for rider, seen in zip(nearby, last_seen) if seen and seen >= cutoff]


def find_rider(conn, order: dict) -> UUID | None:
    """Picks among nearby riders with free capacity, in this order:
    1. fewest earlier offers for this order, so that after a timeout the next
       rider gets a turn before anyone is asked again;
    2. riders with room left even if they accept all their open offers, so a
       rush of orders does not pile up on one rider;
    3. the nearest.
    """
    nearby = online_riders_nearby(order["lat"], order["lng"])
    return conn.cursor(row_factory=scalar_row).execute(
        "SELECT r.id FROM riders r"
        " WHERE r.id = ANY(%(nearby)s::uuid[]) AND r.active_orders < r.capacity"
        " ORDER BY (SELECT count(*) FROM offers f"
        "           WHERE f.order_id = %(order)s AND f.rider_id = r.id),"
        "          r.active_orders + (SELECT count(*) FROM offers f"
        "           WHERE f.rider_id = r.id AND f.status = 'pending'"
        "           AND f.expires_at > now()) >= r.capacity,"
        "          array_position(%(nearby)s::uuid[], r.id)"
        " LIMIT 1",
        {"nearby": nearby, "order": order["id"]},
    ).fetchone()


# ---------- accepting ----------

def accept_offer(rider_id: UUID, offer_id: UUID) -> UUID:
    """One transaction with three conditional updates. If any of them changes
    0 rows, the exception rolls everything back and the rider gets a 409."""
    with pool.connection() as conn:
        offer = conn.execute(
            "SELECT order_id FROM offers WHERE id = %s AND rider_id = %s", (offer_id, rider_id)
        ).fetchone()
        if offer is None:
            raise AppError(404, "not_found", "Offer not found")
        order_id = offer["order_id"]

        # 1. The order still needs a rider. Also locks the order row.
        if not conn.execute(
            "UPDATE orders SET rider_id = %s"
            " WHERE id = %s AND status = 'READY' AND rider_id IS NULL",
            (rider_id, order_id),
        ).rowcount:
            raise AppError(409, "order_unavailable", "This order no longer needs a rider")

        # 2. The offer is still open.
        if not conn.execute(
            "UPDATE offers SET status = 'accepted'"
            " WHERE id = %s AND status = 'pending' AND expires_at > clock_timestamp()",
            (offer_id,),
        ).rowcount:
            raise AppError(409, "offer_expired", "This offer has expired")

        # 3. The rider has room for one more.
        rider = conn.execute(
            "UPDATE riders SET active_orders = active_orders + 1"
            " WHERE id = %s AND active_orders < capacity"
            " RETURNING active_orders >= capacity AS is_full",
            (rider_id,),
        ).fetchone()
        if rider is None:
            raise AppError(409, "rider_full", "You already carry the maximum number of orders")

        blocked = []
        if rider["is_full"]:
            blocked = conn.execute(
                "SELECT order_id FROM offers WHERE rider_id = %s AND status = 'pending'",
                (rider_id,),
            ).fetchall()

    notify(f"order:{order_id}")
    # A full rider cannot take their other offers, so pass those on now.
    for row in blocked:
        enqueue(row["order_id"])
    return order_id
