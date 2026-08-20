"""Opaque cursor encoding is strict about endpoint and value types."""

import uuid
from datetime import UTC, datetime

import pytest

from app.api.pagination import (
    CursorError,
    ScoreCursor,
    TimeCursor,
    decode_cursor,
    encode_score_cursor,
    encode_time_cursor,
)


def test_score_cursor_round_trips() -> None:
    story_id = uuid.uuid4()
    encoded = encode_score_cursor("trend", 72.5, story_id)

    assert decode_cursor(encoded, "trend") == ScoreCursor("trend", 72.5, story_id)


def test_time_cursor_round_trips() -> None:
    story_id = uuid.uuid4()
    at = datetime(2026, 8, 20, 12, 30, tzinfo=UTC)
    encoded = encode_time_cursor("recent", at, story_id)

    assert decode_cursor(encoded, "recent") == TimeCursor("recent", at, story_id)


def test_cursor_cannot_be_reused_on_another_endpoint() -> None:
    encoded = encode_score_cursor("trend", 72.5, uuid.uuid4())

    with pytest.raises(CursorError, match="does not belong"):
        decode_cursor(encoded, "rising")


@pytest.mark.parametrize("value", ["garbage", "", "x" * 513])
def test_malformed_cursor_is_rejected(value: str) -> None:
    with pytest.raises(CursorError, match="invalid cursor"):
        decode_cursor(value, "trend")
