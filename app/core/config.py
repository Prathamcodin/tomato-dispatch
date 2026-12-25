"""All settings come from environment variables (or a local .env file)."""

import os
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# These are in the public repository, so anybody could sign an admin token with them.
DEV_JWT_SECRET = "local-dev-secret-change-me-0123456789"
PUBLISHED = {"", DEV_JWT_SECRET, "change-me-to-a-long-random-string", "change-me", "admin-password-change-me"}
GRADERS_WEBHOOK_SECRET = "whsec_aiopen_r2_test"  # from the brief, so anybody can sign a payment with it


def _edge_header() -> str:
    if "RAILWAY_PROJECT_ID" in os.environ:
        return "X-Real-IP"
    return "CF-Connecting-IP" if "RENDER" in os.environ else ""


class Settings(BaseSettings):
    # .env next to the code, then one in the current folder (which wins); real env vars win over both.
    model_config = SettingsConfigDict(env_file=(PROJECT_ROOT / ".env", ".env"), env_file_encoding="utf-8", extra="ignore")

    # Production unless told otherwise, so a forgotten variable is a clear startup error and not an open door.
    environment: Literal["production", "development", "test"] = "production"
    log_level: str = "INFO"

    # Storage
    # Defaults match docker-compose's host ports, for running the app or tests outside Docker.
    database_url: str = "postgresql+asyncpg://tomato:tomato@localhost:5433/tomato"
    # Per process, and never more (app/core/db.py). Postgres allows 100 connections by default: five processes fit.
    db_pool_size: int = 10
    db_worker_pool_size: int = 9  # reserved for dispatch
    db_pool_timeout_seconds: float = 10.0  # every connection busy: wait this long, then answer 503
    redis_url: str = "redis://localhost:6380/0"
    redis_max_connections: int = 60

    # Auth
    jwt_secret: str = ""
    # A login lasts half a day, and is renewed with its refresh token (app/auth/sessions.py) without a password for a month.
    jwt_ttl_seconds: int = 12 * 3600
    refresh_ttl_days: int = 30
    eval_token_ttl_seconds: int = 7 * 24 * 3600  # the test hook hands out no refresh tokens
    admin_email: str | None = None
    admin_password: str | None = None
    # An admin who may look at everything and change nothing: for judges, or a screen on the wall
    viewer_email: str | None = None
    viewer_password: str | None = None

    # HTTP
    max_body_bytes: int = 1_000_000
    # The one header with the caller's address that the host's edge always overwrites, so a caller cannot fake it.
    # Known for Railway and Render; empty means there is no proxy and the connection's own address counts.
    client_ip_header: str = Field(default_factory=lambda: _edge_header())

    # Payments. The graders sign events with this secret; outside test mode, production refuses to start with it.
    webhook_secret: str = GRADERS_WEBHOOK_SECRET
    webhook_tolerance_seconds: int = 300
    # An order still not paid (in full) this long after the last we heard about its payment is cancelled.
    unpaid_order_timeout_minutes: int = 30
    # Food that nobody could collect for this long is not worth bringing any more: the order is cancelled, the money goes back.
    no_rider_timeout_minutes: int = 120
    # An order of a test run (never a real one) that nobody has touched for so long is closed, whatever it was waiting for.
    test_order_timeout_hours: int = 3

    # Test hook POST /api/eval/actors; off unless EVAL_MODE=true
    eval_mode: bool = False

    # Orders: how far from the restaurant we deliver, in a straight line
    max_delivery_km: float = 15.0

    # Dispatch
    offer_timeout_seconds: int = 30
    rider_offline_after_seconds: int = 60
    dispatch_radius_km: float = 8.0
    dispatch_retry_seconds: float = 2.0
    dispatch_retry_max_seconds: float = 10.0
    # A rider who let an order go is not asked about the same order again for this long.
    rider_reoffer_cooldown_seconds: int = 60
    worker_mode: Literal["embedded", "separate", "off"] = "embedded"
    worker_concurrency: int = 6  # jobs at a time; free riders and retries use one more connection each, one is left for the other loops

    # ETA model
    default_speed_kmh: float = 20.0
    road_factor: float = 1.3

    # AI support
    # Two providers with a free plan (app/support/providers.py). Without a key our own model and plain code answer
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    groq_api_key: str = ""
    groq_model: str = "openai/gpt-oss-120b"
    support_timeout_seconds: float = 25.0
    support_enabled: bool = True
    # Paid AI questions per minute: from one address (anybody can make test customers, so a limit per customer is not
    # enough), and from everybody together. Above either, the plain answer built from the same data is given instead.
    support_ai_per_address_per_minute: int = 30
    support_ai_per_minute: int = 600

    # Watching over it (app/watch.py, docs/RUNBOOK.md); empty means off
    metrics_token: str = ""  # lets Prometheus read GET /metrics; admins always can
    alert_url: str = ""  # where problems are sent: an ntfy.sh topic, or a Slack or Discord webhook
    heartbeat_url: str = ""  # called while all is well: whoever is called notices when the whole server is gone
    watch_api_url: str = "http://localhost:8000"
    backup_dir: str = ""  # where deploy/backup.sh writes
    backup_max_age_hours: float = 3.0
    backup_upload_url: str = ""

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

    @model_validator(mode="after")
    def _refuse_published_secrets(self) -> "Settings":
        if self.environment != "production":
            self.jwt_secret = self.jwt_secret or DEV_JWT_SECRET
            return self
        if self.jwt_secret in PUBLISHED or len(self.jwt_secret) < 32:
            raise ValueError(
                "JWT_SECRET must be a private random value of at least 32 characters. Create one with: "
                'python -c "import secrets; print(secrets.token_urlsafe(48))" (or set ENVIRONMENT=development locally)'
            )
        if self.admin_email and (self.admin_password or "") in PUBLISHED:
            raise ValueError("ADMIN_PASSWORD must not be one of the example values from the repository")
        if self.viewer_email and (self.viewer_password or "") in PUBLISHED:
            raise ValueError("VIEWER_PASSWORD must be set, and not to one of the example values from the repository")
        if not self.eval_mode and (self.webhook_secret == GRADERS_WEBHOOK_SECRET or len(self.webhook_secret) < 32):
            raise ValueError(
                "WEBHOOK_SECRET must be your payment provider's private secret of at least 32 characters: anybody can sign "
                "payments with the one in the brief (for a deployment the graders test, set EVAL_MODE=true)"
            )
        return self


settings = Settings()
