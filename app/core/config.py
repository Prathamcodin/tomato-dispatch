"""All settings come from environment variables (or a local .env file)."""

from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    # .env next to the code, then one in the current folder (which wins); real env vars win over both.
    model_config = SettingsConfigDict(env_file=(PROJECT_ROOT / ".env", ".env"), env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Tomato Dispatch API"
    environment: str = "development"
    log_level: str = "INFO"

    # Storage
    # Defaults match docker-compose's host ports, for running the app or tests outside Docker.
    database_url: str = "postgresql+asyncpg://tomato:tomato@localhost:5433/tomato"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    redis_url: str = "redis://localhost:6380/0"

    # Auth
    jwt_secret: str = "dev-only-secret-change-me-0123456789abcdef"
    jwt_ttl_seconds: int = 7 * 24 * 3600
    admin_email: str | None = None
    admin_password: str | None = None

    # Payments (the graders sign events with this secret)
    webhook_secret: str = "whsec_aiopen_r2_test"
    webhook_tolerance_seconds: int = 300

    # Test hook POST /api/eval/actors; off unless EVAL_MODE=true
    eval_mode: bool = False

    # Dispatch
    offer_timeout_seconds: int = 30
    rider_offline_after_seconds: int = 60
    dispatch_radius_km: float = 8.0
    dispatch_retry_seconds: float = 2.0
    dispatch_retry_max_seconds: float = 10.0
    rider_reoffer_cooldown_seconds: int = 120
    # Optional: take an order back from a rider who accepted it and then sent no ping for this long before
    # pickup. 0 = off, so by default an accepted order never goes to a second rider.
    rider_reassign_after_seconds: int = 0
    worker_mode: Literal["embedded", "separate", "off"] = "embedded"
    worker_concurrency: int = 16

    # ETA model
    default_speed_kmh: float = 20.0
    road_factor: float = 1.3

    # AI support
    support_model: str = "claude-opus-5-5"
    support_timeout_seconds: float = 25.0
    support_enabled: bool = True

    # Rate limiting
    rate_limit_enabled: bool = True

    @field_validator("database_url")
    @classmethod
    def _use_asyncpg(cls, value: str) -> str:
        # Railway and Render hand out postgres:// URLs; SQLAlchemy needs the asyncpg driver.
        if value.startswith("postgres://"):
            value = "postgresql://" + value[len("postgres://") :]
        if value.startswith("postgresql://"):
            value = "postgresql+asyncpg://" + value[len("postgresql://") :]
        return value.replace("sslmode=", "ssl=")


settings = Settings()
