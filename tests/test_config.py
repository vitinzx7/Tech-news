"""Settings loading and secret handling."""

from __future__ import annotations

import os

import pytest
from pydantic import SecretStr, ValidationError

from app.core.config import Settings, get_settings

PASSWORD = SecretStr("s3cret")


def _settings(**overrides: object) -> Settings:
    """Build settings ignoring both ``.env`` and the ambient environment."""
    values = {"debug": False} | overrides
    return Settings(_env_file=None, postgres_password=PASSWORD, **values)  # type: ignore[arg-type]


def test_defaults_are_usable_without_any_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "environ", {})

    settings = _settings()

    assert settings.environment == "local"
    assert settings.debug is False
    assert settings.is_production is False


def test_environment_variables_override_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("POSTGRES_HOST", "db.internal")
    monkeypatch.setenv("POSTGRES_PORT", "6543")

    settings = Settings(_env_file=None, postgres_password=PASSWORD, debug=False)

    assert settings.environment == "production"
    assert settings.is_production is True
    assert settings.postgres_host == "db.internal"
    assert settings.postgres_port == 6543


def test_invalid_environment_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "staging")

    with pytest.raises(ValidationError):
        Settings(_env_file=None, postgres_password=PASSWORD)


def test_missing_password_is_a_startup_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing secret must fail closed, not fall back to a published default."""
    monkeypatch.setattr(os, "environ", {})

    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_debug_is_refused_in_production() -> None:
    with pytest.raises(ValidationError, match="DEBUG must be false"):
        _settings(environment="production", debug=True)


def test_debug_is_allowed_outside_production() -> None:
    assert _settings(environment="local", debug=True).debug is True


def test_database_url_is_built_from_the_parts() -> None:
    settings = _settings(
        postgres_user="alice",
        postgres_host="db",
        postgres_port=5432,
        postgres_db="signals",
    )

    assert settings.database_url == "postgresql+asyncpg://alice:s3cret@db:5432/signals"


def test_password_is_not_exposed_by_repr_or_dump() -> None:
    settings = _settings()

    assert "s3cret" not in repr(settings)
    assert "s3cret" not in str(settings.model_dump())


def test_blank_optional_github_token_is_treated_as_absent() -> None:
    assert _settings(github_token="").github_token is None
    assert _settings(github_token="   ").github_token is None


def test_port_out_of_range_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _settings(postgres_port=70000)


def test_api_default_limit_cannot_exceed_its_maximum() -> None:
    with pytest.raises(ValidationError, match="API_DEFAULT_LIMIT"):
        _settings(api_default_limit=50, api_max_limit=20)


def test_sse_total_buffer_capacity_is_bounded() -> None:
    with pytest.raises(ValidationError, match="SSE_MAX_SUBSCRIBERS"):
        _settings(sse_max_subscribers=1000, sse_queue_size=1000)


def test_scheduler_work_is_bounded() -> None:
    with pytest.raises(ValidationError):
        _settings(scheduler_claim_limit=101)
    with pytest.raises(ValidationError):
        _settings(scheduler_source_concurrency=33)
    with pytest.raises(ValidationError):
        _settings(pipeline_max_batches_per_cycle=21)
    with pytest.raises(ValidationError):
        _settings(metrics_max_sources=5001)


def test_get_settings_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    # DEBUG is intentionally generic for `.env` ergonomics, but the host that
    # runs this suite may use it for an unrelated non-boolean value.
    monkeypatch.delenv("DEBUG", raising=False)
    get_settings.cache_clear()
    try:
        assert get_settings() is get_settings()
    finally:
        get_settings.cache_clear()
