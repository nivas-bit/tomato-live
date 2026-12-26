"""All settings come from environment variables (or a local .env file)."""
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # No defaults here: the app refuses to start if one is missing.
    database_url: str
    redis_url: str
    jwt_secret: str = Field(min_length=32)
    webhook_secret: str = Field(min_length=8)

    # Off by default, because this endpoint hands out login tokens.
    eval_actors_enabled: bool = False

    # If set, demo accounts with this password are created at startup.
    demo_password: str = ""

    # Dispatch
    dispatch_radius_km: float = 5
    offer_seconds: int = 30
    dispatch_retry_seconds: int = 5
    dispatch_give_up_minutes: int = 30
    rider_offline_seconds: int = 60

    # Tracking: average speed used to turn distance into an ETA.
    rider_speed_kmh: float = 20

    # Support. Without a key, answers are built from the database.
    anthropic_api_key: str = ""
    support_model: str = "claude-opus-5-6"

    # Requests per minute for one logged-in user.
    rate_limit_per_minute: int = 600


settings = Settings()
