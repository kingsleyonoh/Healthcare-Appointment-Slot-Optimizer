"""Application configuration via Pydantic Settings.

Reads environment variables (or .env file) and provides a typed,
validated settings object. Use ``get_settings()`` for a cached singleton.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, computed_field
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """Typed application configuration."""

    # --- Server ---
    HOST: str = "0.0.0.0"
    PORT: int = 8000
    ENV: str = "development"
    API_KEYS: str = Field(default="", repr=False)
    CORS_ALLOWED_ORIGINS: str = ""
    MAX_REQUEST_BODY_BYTES: int = Field(default=1_048_576, ge=1024, le=10_485_760)
    RATE_LIMIT_MAX_REQUESTS: int = Field(default=200, ge=1, le=10_000)
    RATE_LIMIT_WINDOW_SECONDS: int = Field(default=60, ge=1, le=3600)

    # --- Database ---
    DATABASE_URL: str = Field(
        default="postgresql+asyncpg://postgres:devpass@localhost:5434/scheduler",
        repr=False,
    )
    DB_POOL_SIZE: int = Field(default=5, ge=1, le=50)
    DB_MAX_OVERFLOW: int = Field(default=10, ge=0, le=100)
    DB_POOL_TIMEOUT: int = Field(default=30, ge=1, le=120)
    DB_POOL_RECYCLE: int = Field(default=1800, ge=60, le=86400)
    DB_COMMAND_TIMEOUT: float = Field(default=30.0, ge=1.0, le=120.0)
    DB_ECHO: bool = False

    # --- Scheduling ---
    SLOT_INCREMENT_MINUTES: int = Field(default=15, ge=5, le=120)
    DEFAULT_BUFFER_MINUTES: int = Field(default=10, ge=0, le=240)
    MAX_DAILY_APPOINTMENTS: int = Field(default=20, ge=1, le=200)
    OVERBOOK_DEFAULT: int = Field(default=0, ge=0, le=50)

    # --- Notification Hub ---
    NOTIFICATION_HUB_URL: str = ""
    NOTIFICATION_HUB_API_KEY: str = Field(default="", repr=False)
    NOTIFICATION_HUB_ENABLED: bool = False
    NOTIFICATION_HUB_TIMEOUT_SECONDS: float = Field(default=5.0, ge=0.5, le=30.0)
    NOTIFICATION_HUB_CONNECT_TIMEOUT_SECONDS: float = Field(default=2.0, ge=0.5, le=15.0)

    # --- Monitoring ---
    BETTERSTACK_HEARTBEAT_URL: str = Field(default="", repr=False)

    # --- Logging ---
    LOG_LEVEL: str = "info"

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}

    @computed_field(repr=False)  # type: ignore[prop-decorator]
    @property
    def api_keys_list(self) -> list[str]:
        """Split comma-separated API_KEYS string into a list."""
        if not self.API_KEYS:
            return []
        return [k.strip() for k in self.API_KEYS.split(",") if k.strip()]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def cors_origins_list(self) -> list[str]:
        """Split comma-separated CORS_ALLOWED_ORIGINS into explicit origins.

        Wildcard '*' entries are rejected (fail closed).
        """
        if not self.CORS_ALLOWED_ORIGINS:
            return []
        return [
            o.strip()
            for o in self.CORS_ALLOWED_ORIGINS.split(",")
            if o.strip() and o.strip() != "*"
        ]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached Settings singleton."""
    return Settings()
