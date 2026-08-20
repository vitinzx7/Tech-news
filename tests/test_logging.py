"""Structured logging output."""

from __future__ import annotations

import json
import logging

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.core.logging import JsonFormatter, configure_logging


def _record(*, exc_info: object = None, **extra: object) -> logging.LogRecord:
    record = logging.LogRecord(
        name="app.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="collector_finished",
        args=None,
        exc_info=exc_info,  # type: ignore[arg-type]
    )
    record.__dict__.update(extra)
    return record


def test_formatter_emits_single_line_json() -> None:
    output = JsonFormatter().format(_record())

    assert "\n" not in output
    payload = json.loads(output)
    assert payload["level"] == "INFO"
    assert payload["logger"] == "app.test"
    assert payload["message"] == "collector_finished"
    assert payload["timestamp"].endswith("+00:00")


def test_formatter_includes_structured_extras() -> None:
    payload = json.loads(JsonFormatter().format(_record(source="hackernews", items=42)))

    assert payload["source"] == "hackernews"
    assert payload["items"] == 42


def test_extras_cannot_shadow_the_base_fields() -> None:
    payload = json.loads(JsonFormatter().format(_record(level="TRACE", message="spoofed")))

    assert payload["level"] == "INFO"
    assert payload["message"] == "collector_finished"


def test_uvicorn_terminal_noise_is_dropped() -> None:
    payload = json.loads(JsonFormatter().format(_record(color_message="\x1b[32mok\x1b[0m")))

    assert "color_message" not in payload


def test_secrets_are_redacted_in_the_payload() -> None:
    payload = json.loads(JsonFormatter().format(_record(token=SecretStr("hunter2"))))

    assert "hunter2" not in json.dumps(payload)


def test_exception_is_rendered() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        payload = json.loads(JsonFormatter().format(_record(exc_info=sys.exc_info())))

    assert "ValueError: boom" in payload["exception"]


def _settings(**overrides: object) -> Settings:
    values = {"debug": False} | overrides
    return Settings(_env_file=None, postgres_password=SecretStr("x"), **values)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _restore_root_logger() -> object:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    library_levels = {
        name: logging.getLogger(name).level for name in ("httpx", "httpcore")
    }
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    for name, library_level in library_levels.items():
        logging.getLogger(name).setLevel(library_level)


def test_configure_logging_is_idempotent() -> None:
    settings = _settings()

    configure_logging(settings)
    configure_logging(settings)

    assert len(logging.getLogger().handlers) == 1


def test_plain_text_mode_does_not_emit_json() -> None:
    configure_logging(_settings(log_json=False))

    (handler,) = logging.getLogger().handlers
    formatted = handler.format(_record())

    assert not formatted.startswith("{")
    assert "collector_finished" in formatted


def test_uvicorn_loggers_are_reparented() -> None:
    uvicorn_logger = logging.getLogger("uvicorn.error")
    uvicorn_logger.addHandler(logging.NullHandler())

    configure_logging(_settings())

    assert uvicorn_logger.handlers == []
    assert uvicorn_logger.propagate is True


def test_outbound_http_access_logs_are_suppressed() -> None:
    configure_logging(_settings(log_level="INFO"))

    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING
    assert logging.getLogger("httpcore").getEffectiveLevel() == logging.WARNING
