"""One shared Redis client, the key names we use, and two small helpers."""
import logging
import time

import redis

from app.config import settings
from app.errors import AppError

log = logging.getLogger(__name__)

redis_client = redis.Redis.from_url(
    settings.redis_url,
    decode_responses=True,  # return str, not bytes
    socket_connect_timeout=3,
    socket_timeout=10,
)

# The worker refreshes this key; it expires by itself if the worker stops.
WORKER_HEARTBEAT_KEY = "worker:heartbeat"
RIDER_LOCATIONS_KEY = "riders:geo"  # GEO set: where each rider is
RIDER_LAST_SEEN_KEY = "riders:last_seen"  # sorted set: time of each last ping
DISPATCH_QUEUE_KEY = "dispatch:queue"  # sorted set: order id -> time it is due


def notify(channel: str) -> None:
    """Tell live trackers that something changed. They then re-read the state.

    Called after the database commit, so a Redis problem must not turn a
    successful request into an error.
    """
    try:
        redis_client.publish(channel, "changed")
    except redis.RedisError as exc:
        log.warning("Could not publish to %s: %s", channel, exc)


def check_rate_limit(name: str, limit_per_minute: int) -> None:
    """Count requests in the current minute and refuse those over the limit."""
    key = f"rate:{name}:{int(time.time() // 60)}"
    try:
        count, _ = redis_client.pipeline().incr(key).expire(key, 120).execute()
    except redis.RedisError as exc:
        log.warning("Rate limit skipped, Redis unavailable: %s", exc)
        return
    if count > limit_per_minute:
        raise AppError(429, "rate_limited", "Too many requests, try again in a minute")
