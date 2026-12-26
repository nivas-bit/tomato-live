"""Creates one demo account per role. Run with: python -m app.seed

Does nothing unless DEMO_PASSWORD is set. Safe to run at every start.
"""
from app.auth import Location, create_user, hash_password
from app.config import settings
from app.db import pool

DEMO_LOCATION = Location(lat=12.9716, lng=77.5946)  # central Bengaluru


def seed() -> None:
    with pool.connection() as conn:
        for role in ("customer", "restaurant", "rider", "admin"):
            email = f"{role}@tomato.test"
            # Already there? Then only make sure the password is the current one.
            updated = conn.execute(
                "UPDATE users SET password_hash = %s WHERE email = %s",
                (hash_password(settings.demo_password), email),
            ).rowcount
            if not updated:
                create_user(
                    conn, role, f"Demo {role}", email, settings.demo_password, DEMO_LOCATION
                )


if __name__ == "__main__":
    if settings.demo_password:
        with pool:
            seed()
        print("Demo accounts are ready")
    else:
        print("DEMO_PASSWORD is not set, skipping demo accounts")
