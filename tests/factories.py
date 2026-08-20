"""Small builders for domain objects used across the database tests.

Deliberately plain functions instead of a factory library: they take the
fields a test actually cares about and fill in the rest, which keeps each test
readable without adding a dependency.
"""

from __future__ import annotations

import hashlib
import itertools
from datetime import UTC, datetime, timedelta
from typing import Any

from app.domain.enums import ItemType, SourceKind, StoryStatus
from app.domain.models import (
    NormalizedItem,
    RawItem,
    Source,
    Story,
    StoryTopic,
    Topic,
    TrendSnapshot,
)

NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)

# The database the tests run against is migrated for real, and one of those
# migrations seeds the default sources. A factory slug must therefore be
# unique by construction, or a test would collide with production defaults.
_slug_counter = itertools.count()


def make_source(slug: str | None = None, **overrides: Any) -> Source:
    slug = slug or f"test-source-{next(_slug_counter)}"
    defaults: dict[str, Any] = {
        "slug": slug,
        "name": slug.title(),
        "kind": SourceKind.SOCIAL,
        "collector": "hackernews",
        "config": {},
        "weight": 1.0,
        "enabled": True,
        "poll_interval_seconds": 300,
    }
    return Source(**(defaults | overrides))


def make_raw_item(source: Source, external_id: str = "1", **overrides: Any) -> RawItem:
    # Referenced by id, not by object, exactly as the collectors do: rows built
    # this way are not tied to whichever session loaded the source.
    defaults: dict[str, Any] = {
        "source_id": source.id,
        "external_id": external_id,
        "item_type": ItemType.ARTICLE,
        # Distinct per item by default: two rows with the same headline and
        # URL from one source really are the same publication, and the
        # pipeline is right to collapse them.
        "title": f"Headline {external_id}",
        "url": f"https://example.test/{external_id}",
        "author": "someone",
        "published_at": NOW,
        "raw_metadata": {"points": 120},
    }
    return RawItem(**(defaults | overrides))


def make_normalized_item(raw_item: RawItem, **overrides: Any) -> NormalizedItem:
    # Distinct per item, like the raw factory: one source cannot publish the
    # same canonical URL twice, and the database enforces it.
    marker = raw_item.external_id
    defaults: dict[str, Any] = {
        "raw_item_id": raw_item.id,
        "source_id": raw_item.source_id,
        "item_type": raw_item.item_type,
        "title": "Python 3.14 released",
        "title_fingerprint": "python 314 released",
        "title_tokens": ["python", "314", "released"],
        "url": f"https://example.test/python-314/{marker}",
        "url_hash": hashlib.sha256(marker.encode()).hexdigest(),
        "domain": "example.test",
        "published_at": NOW,
        "score": 120,
        "comments": 40,
    }
    return NormalizedItem(**(defaults | overrides))


def make_story(**overrides: Any) -> Story:
    defaults: dict[str, Any] = {
        "title": "Python 3.14 released",
        "title_tokens": ["python", "314", "released"],
        "first_seen_at": NOW,
        "last_activity_at": NOW + timedelta(hours=2),
        "items_count": 0,
        "sources_count": 0,
        "engagement": 0,
        "trend_score": 50.0,
        "rising_score": 10.0,
        "status": StoryStatus.NEW,
    }
    return Story(**(defaults | overrides))


def make_topic(slug: str = "programming", **overrides: Any) -> Topic:
    defaults: dict[str, Any] = {"slug": slug, "name": slug.replace("-", " ").title()}
    return Topic(**(defaults | overrides))


def make_snapshot(story: Story, score: float = 50.0, **overrides: Any) -> TrendSnapshot:
    defaults: dict[str, Any] = {
        "story": story,
        "score": score,
        "rising_score": 0.0,
        "sources_count": 1,
        "items_count": 1,
        "engagement": 100,
        "calculated_at": NOW,
    }
    return TrendSnapshot(**(defaults | overrides))


def link_topic(story: Story, topic: Topic, confidence: float = 1.0) -> StoryTopic:
    """Attach a topic to a story with an explicit confidence."""
    return StoryTopic(story=story, topic=topic, confidence=confidence)
