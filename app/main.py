"""The web application. Run with: uvicorn app.main:app"""
import asyncio
import logging
from contextlib import asynccontextmanager

import psycopg
import redis
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout

from app import auth, eval, orders, payments, riders, support, tracking
from app.db import pool
from app.errors import register_error_handlers
from app.redis_client import WORKER_HEARTBEAT_KEY, redis_client

logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Runs once at startup...
    pool.open()
    hub_task = asyncio.create_task(tracking.hub.run())
    yield
    # ...and once at shutdown.
    hub_task.cancel()
    pool.close()


app = FastAPI(
    title="Tomato Live",
    description="Food order dispatch and live tracking",
    version="1.0.0",
    lifespan=lifespan,
)
register_error_handlers(app)
for module in (auth, orders, payments, riders, tracking, support, eval):
    app.include_router(module.router)


def check_database() -> bool:
    try:
        with pool.connection(timeout=3) as conn:
            conn.execute("SELECT 1")
        return True
    except (psycopg.Error, PoolTimeout):
        return False


def check_redis_and_worker() -> tuple[bool, bool]:
    try:
        return True, redis_client.exists(WORKER_HEARTBEAT_KEY) == 1
    except redis.RedisError:
        return False, False


@app.get("/health", tags=["system"])
def health():
    """200 when the database, Redis and the worker are all up, otherwise 503."""
    redis_ok, worker_ok = check_redis_and_worker()
    checks = {"database": check_database(), "redis": redis_ok, "worker": worker_ok}
    healthy = all(checks.values())
    body = {
        "status": "ok" if healthy else "unhealthy",
        "checks": {name: "ok" if ok else "down" for name, ok in checks.items()},
    }
    return JSONResponse(body, status_code=200 if healthy else 503)
