"""Applies new SQL files from app/migrations, in name order.

Run with: python -m app.migrate

The schema_migrations table remembers which files already ran, so running
this again is safe. Everything happens in one transaction: if a file fails,
nothing is changed.
"""
from pathlib import Path

import psycopg

from app.config import settings

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
LOCK_ID = 727001  # any fixed number; it only has to be the same everywhere


def migrate(database_url: str, folder: Path = MIGRATIONS_DIR) -> list[str]:
    applied = []
    with psycopg.connect(database_url) as conn:
        # If two servers start together, the second waits here for the first.
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " name text PRIMARY KEY,"
            " applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {row[0] for row in conn.execute("SELECT name FROM schema_migrations")}
        for file in sorted(folder.glob("*.sql")):
            if file.name in done:
                continue
            conn.execute(file.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (file.name,))
            applied.append(file.name)
    return applied


if __name__ == "__main__":
    print("Migrations applied:", migrate(settings.database_url) or "none (up to date)")
