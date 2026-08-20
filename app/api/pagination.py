"""Small opaque keyset cursors for public list endpoints."""

from __future__ import annotations

import base64
import json
import math
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

CursorKind = Literal["trend", "rising", "recent", "search"]
MAX_CURSOR_LENGTH = 512


class CursorError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ScoreCursor:
    kind: Literal["trend", "rising"]
    score: float
    story_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class TimeCursor:
    kind: Literal["recent", "search"]
    at: datetime
    story_id: uuid.UUID


PageCursor = ScoreCursor | TimeCursor


def encode_score_cursor(kind: Literal["trend", "rising"], score: float, story_id: uuid.UUID) -> str:
    return _encode([1, kind, score, str(story_id)])


def encode_time_cursor(
    kind: Literal["recent", "search"], at: datetime, story_id: uuid.UUID
) -> str:
    return _encode([1, kind, at.isoformat(), str(story_id)])


def decode_cursor(value: str, expected: CursorKind) -> PageCursor:
    if not value or len(value) > MAX_CURSOR_LENGTH:
        raise CursorError("invalid cursor")
    try:
        padding = "=" * (-len(value) % 4)
        payload = base64.b64decode(value + padding, altchars=b"-_", validate=True)
        data = json.loads(payload)
        if not isinstance(data, list) or len(data) != 4 or data[0] != 1 or data[1] != expected:
            raise CursorError("cursor does not belong to this endpoint")
        story_id = uuid.UUID(data[3])
        if expected == "trend" or expected == "rising":
            score = float(data[2])
            if not math.isfinite(score) or not 0 <= score <= 100:
                raise CursorError("invalid cursor score")
            return ScoreCursor(expected, score, story_id)
        at = datetime.fromisoformat(data[2])
        if at.tzinfo is None or at.utcoffset() is None:
            raise CursorError("cursor timestamp has no timezone")
        if expected == "recent" or expected == "search":
            return TimeCursor(expected, at, story_id)
        raise CursorError("cursor does not belong to this endpoint")
    except (CursorError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        if isinstance(exc, CursorError):
            raise
        raise CursorError("invalid cursor") from exc


def _encode(data: list[object]) -> str:
    payload = json.dumps(data, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")
