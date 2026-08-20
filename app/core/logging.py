"""Structured logging setup.

Logs are emitted as one JSON object per line so they can be shipped to any log
backend without a parsing rule. A plain-text formatter is kept for local
development, where JSON is harder to read.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

from app.core.config import Settings

# Attributes present on every ``LogRecord``; anything else was passed by the
# caller through ``extra=...`` and belongs in the structured payload.
_RESERVED_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {
    "asctime",
    "message",
    "taskName",
    # Injected by uvicorn's formatter; pure terminal noise in JSON output.
    "color_message",
}


class JsonFormatter(logging.Formatter):
    """Render a log record as a single-line JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            key: value for key, value in record.__dict__.items() if key not in _RESERVED_ATTRS
        }
        # Written last so a caller's ``extra`` can never shadow the fields that
        # every log query relies on.
        payload |= {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        # ``default=str`` also renders SecretStr as its redacted form.
        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(settings: Settings) -> None:
    """Install the root logging handler. Idempotent: safe to call repeatedly."""
    handler = logging.StreamHandler(sys.stdout)
    if settings.log_json:
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-8s %(name)s: %(message)s"))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(settings.log_level)

    # Uvicorn installs its own handlers; make them defer to ours so the output
    # stays uniformly structured.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True

    # httpx's INFO access line includes the complete outbound URL, including
    # query parameters from operator-configured feeds. Collector logs carry
    # source and host context without copying those values.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
