import psycopg
import pytest
from pydantic import BaseModel, ValidationError

from app import worker
from app.config import Settings, settings
from app.errors import AppError
from app.main import app
from app.migrate import migrate
from app.redis_client import WORKER_HEARTBEAT_KEY, redis_client


class Body(BaseModel):
    count: int


# Small routes that exist only in tests, to trigger each kind of error.
@app.get("/test/app-error", include_in_schema=False)
def raise_app_error():
    raise AppError(409, "conflict", "Already taken")


@app.get("/test/crash", include_in_schema=False)
def crash():
    raise RuntimeError("secret detail")


@app.post("/test/validate", include_in_schema=False)
def validate(body: Body):
    return body


def test_health_ok_when_worker_has_reported(client):
    worker.heartbeat()
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "checks": {"database": "ok", "redis": "ok", "worker": "ok"},
    }


def test_health_503_when_worker_is_missing(client):
    redis_client.delete(WORKER_HEARTBEAT_KEY)
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json()["checks"]["worker"] == "down"


def test_worker_heartbeat_expires(client):
    worker.heartbeat()
    assert 0 < redis_client.ttl(WORKER_HEARTBEAT_KEY) <= worker.HEARTBEAT_TTL_SECONDS


def test_docs_are_served(client):
    assert client.get("/docs").status_code == 200


def test_unknown_url_uses_error_format(client):
    response = client.get("/nope")
    assert response.status_code == 404
    assert response.json() == {"error": {"code": "not_found", "message": "Not Found"}}


def test_wrong_method_uses_error_format(client):
    response = client.post("/health")
    assert response.status_code == 405
    assert response.json()["error"]["code"] == "method_not_allowed"


def test_app_error_uses_error_format(client):
    response = client.get("/test/app-error")
    assert response.status_code == 409
    assert response.json() == {"error": {"code": "conflict", "message": "Already taken"}}


def test_validation_error_names_the_field(client):
    response = client.post("/test/validate", json={"count": "abc"})
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "validation_error"
    assert error["details"][0]["field"] == "body.count"


def test_crash_hides_internal_details(client):
    response = client.get("/test/crash")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "secret detail" not in response.text


def test_short_jwt_secret_is_rejected():
    with pytest.raises(ValidationError):
        Settings(jwt_secret="short")


@pytest.fixture
def cleanup_migration_test():
    yield
    with psycopg.connect(settings.database_url) as conn:
        conn.execute("DROP TABLE IF EXISTS migration_test")
        conn.execute("DELETE FROM schema_migrations WHERE name LIKE 'test_%'")


def test_migrations_run_once(tmp_path, cleanup_migration_test):
    (tmp_path / "test_001.sql").write_text("CREATE TABLE migration_test (id int);")
    assert migrate(settings.database_url, tmp_path) == ["test_001.sql"]
    assert migrate(settings.database_url, tmp_path) == []


def test_failed_migration_changes_nothing(tmp_path, cleanup_migration_test):
    (tmp_path / "test_001.sql").write_text("CREATE TABLE migration_test (id int);")
    (tmp_path / "test_002.sql").write_text("THIS IS NOT SQL;")
    with pytest.raises(psycopg.Error):
        migrate(settings.database_url, tmp_path)
    with psycopg.connect(settings.database_url) as conn:
        assert conn.execute("SELECT to_regclass('migration_test')").fetchone() == (None,)
