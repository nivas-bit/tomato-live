"""Test setup. Settings are placed in the environment BEFORE importing the app,
and point at a separate test database so tests never touch real data."""
import os

os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql://tomato:tomato@127.0.0.1:5544/tomato_test"
)
os.environ["REDIS_URL"] = os.environ.get("TEST_REDIS_URL", "redis://127.0.0.1:6379/1")
os.environ["JWT_SECRET"] = "test-only-secret-that-is-32-chars-long"
os.environ["WEBHOOK_SECRET"] = "whsec_aiopen_r2_test"
os.environ["EVAL_ACTORS_ENABLED"] = "true"
os.environ["ANTHROPIC_API_KEY"] = ""  # tests never call the real LLM

import logging
import random
import threading
import time

import httpx
import psycopg
import pytest
import uvicorn

from app.config import settings
from app.main import app
from app.migrate import migrate
from app.redis_client import redis_client
from tests.helpers import World

PORT = 8765
logging.getLogger("httpx").setLevel(logging.WARNING)


@pytest.fixture(scope="session")
def client():
    """An HTTP client talking to a real server that runs in a thread, so
    parallel requests in the tests are really parallel."""
    migrate(settings.database_url)
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("TRUNCATE users CASCADE")
    redis_client.flushdb()

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        assert thread.is_alive(), "test server did not start"
        time.sleep(0.05)
    with httpx.Client(base_url=f"http://127.0.0.1:{PORT}", timeout=30) as http:
        yield http
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture
def new_world(client):
    """Makes actors around a random place, so other riders are far away."""
    def make():
        near = {"lat": random.uniform(-60, 60), "lng": random.uniform(-170, 170)}
        return World(client, near)
    return make


@pytest.fixture
def world(new_world):
    return new_world()


@pytest.fixture
def db(client):
    with psycopg.connect(settings.database_url, autocommit=True) as conn:
        yield conn
