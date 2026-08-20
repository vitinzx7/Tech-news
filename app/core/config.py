"""Application settings.

All configuration comes from environment variables (optionally seeded by a
local ``.env`` file that is never committed). Secrets are typed as
``SecretStr`` so they are redacted from ``repr()`` and from any serialization
of the settings object.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["local", "test", "production"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class Settings(BaseSettings):
    """Runtime configuration for the Tech Signals API."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        frozen=True,
    )

    # -- Application ---------------------------------------------------
    app_name: str = "Tech Signals API"
    environment: Environment = "local"
    debug: bool = False

    # -- Logging -------------------------------------------------------
    log_level: LogLevel = "INFO"
    log_json: bool = True

    # -- Database ------------------------------------------------------
    postgres_host: str = "localhost"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_user: str = "techsignals"
    # No default: a missing secret must stop the process, not silently fall
    # back to a value published in this repository.
    postgres_password: SecretStr
    postgres_db: str = "techsignals"
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_connect_timeout: float = Field(default=5.0, gt=0, le=60)
    db_pool_timeout: float = Field(default=5.0, gt=0, le=60)
    # Logs every statement with its bound parameters. Never enable in
    # production: collected items contain author handles and post content.
    db_echo: bool = False

    @model_validator(mode="after")
    def _reject_debug_in_production(self) -> Settings:
        """Starlette's debug handler returns tracebacks -- and the DSN -- to callers.

        One mistyped environment variable should not turn every 500 response
        into a source-code and credential disclosure.
        """
        if self.environment == "production" and self.debug:
            raise ValueError("DEBUG must be false when ENVIRONMENT is 'production'")
        return self

    @property
    def database_url(self) -> str:
        """SQLAlchemy async DSN.

        Deliberately a plain property and not a ``computed_field``: a computed
        field is included in ``repr()`` and ``model_dump()``, which would leak
        the password into any log line that dumps the settings object.
        """
        return (
            f"postgresql+asyncpg://{self.postgres_user}:"
            f"{self.postgres_password.get_secret_value()}@"
            f"{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings singleton.

    Cached so that every module observes the same immutable configuration and
    so tests can reset it deterministically via ``get_settings.cache_clear()``.
    """
    return Settings()
