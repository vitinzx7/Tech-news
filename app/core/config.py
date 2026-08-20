"""Application settings.

All configuration comes from environment variables (optionally seeded by a
local ``.env`` file that is never committed). Secrets are typed as
``SecretStr`` so they are redacted from ``repr()`` and from any serialization
of the settings object.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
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

    # -- Outbound HTTP -------------------------------------------------
    http_connect_timeout: float = Field(default=5.0, gt=0, le=60)
    http_read_timeout: float = Field(default=15.0, gt=0, le=120)
    #: Wall-clock budget for a whole fetch, redirects and streaming included.
    #: The read timeout only bounds the gap between reads, so a server that
    #: drips one byte per second passes it indefinitely.
    http_total_timeout: float = Field(default=45.0, gt=0, le=600)
    #: Ceiling on the *decompressed* body a collector will hold in memory.
    http_max_response_bytes: int = Field(default=5 * 1024 * 1024, ge=1024, le=64 * 1024 * 1024)
    http_max_redirects: int = Field(default=3, ge=0, le=10)
    http_max_connections: int = Field(default=16, ge=1, le=100)
    http_user_agent: str = "tech-signals/0.1 (+https://github.com/tech-signals)"
    #: Disables the SSRF address filter. Only ever true in tests, where the
    #: mock transport never opens a socket anyway.
    http_allow_private_hosts: bool = False

    # -- Collectors ----------------------------------------------------
    collector_retry_attempts: int = Field(default=3, ge=1, le=10)
    collector_retry_base_delay: float = Field(default=0.5, gt=0, le=30)
    collector_retry_max_delay: float = Field(default=30.0, gt=0, le=300)
    #: How many item detail requests a single collector run may have open.
    collector_max_concurrency: int = Field(default=8, ge=1, le=64)
    #: Wall-clock budget for one source's whole run. Retries and per-item
    #: fetches multiply, so without this a slow source can outlive its own
    #: poll interval and starve the sources queued behind it.
    collector_deadline_seconds: float = Field(default=120.0, gt=0, le=1800)
    #: Optional. Raises the GitHub quota from 60 to 5000 requests per hour;
    #: the collector works without it, just with a longer poll interval.
    github_token: SecretStr | None = None

    # -- Continuous pipeline -----------------------------------------
    scheduler_enabled: bool = True
    #: How often an idle scheduler looks for newly due sources. Source rows
    #: still own their actual polling interval; this is only the wake-up tick.
    scheduler_tick_seconds: float = Field(default=10.0, ge=1, le=300)
    #: Sources are claimed in a short database transaction before any network
    #: I/O, so multiple API replicas cannot poll the same source concurrently.
    scheduler_claim_limit: int = Field(default=8, ge=1, le=100)
    scheduler_source_concurrency: int = Field(default=4, ge=1, le=32)
    scheduler_shutdown_timeout_seconds: float = Field(default=15.0, gt=0, le=120)
    #: Empty queues still need periodic maintenance so old stories can cool.
    pipeline_processing_interval_seconds: float = Field(default=60.0, ge=10, le=900)
    #: Prevent a backlog from monopolizing the API process in one cycle.
    pipeline_max_batches_per_cycle: int = Field(default=4, ge=1, le=20)

    # -- Process-local metrics ---------------------------------------
    #: Cardinality guard for per-source metrics. Aggregate counters continue
    #: even when operator-created source churn reaches this ceiling.
    metrics_max_sources: int = Field(default=200, ge=1, le=5000)

    # -- Deduplication -------------------------------------------------
    #: Two headlines this far apart are not the same news, however alike they
    #: read. It also bounds the candidate query, which is what keeps
    #: deduplication from getting slower as the archive grows.
    dedup_window_hours: float = Field(default=48.0, gt=0, le=720)
    #: Hard ceiling on one normalization batch. A multi-row INSERT costs one
    #: bind parameter per column per row and the driver refuses past 32767,
    #: so raising the batch size to drain a backlog faster would instead wedge
    #: the queue: the failure happens before the rows are marked done, and the
    #: next cycle retries the same doomed batch.
    normalization_batch_limit: int = Field(default=500, ge=1, le=1500)
    #: Ceiling on how many neighbours one item is compared against.
    dedup_max_candidates: int = Field(default=120, ge=1, le=1000)
    #: Above this, two items are treated as reports of the same happening.
    #:
    #: Calibrated twice. The labelled corpus in tests/test_deduplication.py
    #: recalls all 12 true pairs at this value, with 4 of its 11 negatives
    #: merged -- but every negative there is a deliberate near-miss, so that
    #: is a floor, not an estimate. Scoring all in-window pairs of a real
    #: 449-item corpus collected from the live sources gives 19 pairs at or
    #: above it, roughly 11 of them genuine.
    #:
    #: The residual false positives have one shape: a *publisher series*.
    #: Phoronix's "... For Linux 7.3" run, Kubernetes' "v1.36: ..." blog
    #: series and LWN's "Security updates for <weekday>" all share a release
    #: token plus house style while being different stories. Every one is
    #: same-source; cross-source pairs at this threshold are almost all
    #: correct. That asymmetry is a clustering policy question -- independent
    #: corroboration is stronger evidence than one publisher's own series --
    #: and belongs to the block that groups items, not to the scorer.
    dedup_similarity_threshold: float = Field(default=0.62, ge=0, le=1)

    # -- Story clustering ---------------------------------------------
    #: Stories are live events, not permanent bags of similar headlines.
    #: This window both expresses that rule and bounds the candidate query.
    clustering_window_hours: float = Field(default=72.0, gt=0, le=720)
    clustering_batch_limit: int = Field(default=500, ge=1, le=1500)
    clustering_max_candidates: int = Field(default=80, ge=1, le=500)
    #: Independent sources are stronger evidence than one publisher using
    #: the same house style repeatedly.
    clustering_similarity_threshold: float = Field(default=0.62, ge=0, le=1)
    clustering_same_source_threshold: float = Field(default=0.86, ge=0, le=1)

    # -- Trend engine -------------------------------------------------
    trend_snapshot_interval_seconds: int = Field(default=300, ge=60, le=3600)
    trend_max_stories_per_run: int = Field(default=1000, ge=1, le=10_000)
    trend_active_window_hours: float = Field(default=168.0, gt=0, le=2160)
    trend_recency_half_life_hours: float = Field(default=18.0, gt=0, le=168)

    # -- Public API and SSE -------------------------------------------
    api_default_limit: int = Field(default=20, ge=1, le=100)
    api_max_limit: int = Field(default=100, ge=1, le=200)
    api_story_items_limit: int = Field(default=100, ge=1, le=500)
    sse_max_subscribers: int = Field(default=100, ge=1, le=10_000)
    sse_queue_size: int = Field(default=100, ge=1, le=1000)
    sse_heartbeat_seconds: float = Field(default=15.0, ge=1, le=60)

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

    @field_validator("github_token", mode="before")
    @classmethod
    def _blank_optional_secret_is_absent(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def _reject_debug_in_production(self) -> Settings:
        """Starlette's debug handler returns tracebacks -- and the DSN -- to callers.

        One mistyped environment variable should not turn every 500 response
        into a source-code and credential disclosure.
        """
        if self.environment == "production" and self.debug:
            raise ValueError("DEBUG must be false when ENVIRONMENT is 'production'")
        if self.api_default_limit > self.api_max_limit:
            raise ValueError("API_DEFAULT_LIMIT must not exceed API_MAX_LIMIT")
        if self.sse_max_subscribers * self.sse_queue_size > 200_000:
            raise ValueError("SSE_MAX_SUBSCRIBERS * SSE_QUEUE_SIZE must not exceed 200000")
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
