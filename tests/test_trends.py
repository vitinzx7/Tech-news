"""Trend scoring properties and PostgreSQL snapshot persistence."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.database.session import Database
from app.domain.enums import SourceKind, StoryStatus
from app.domain.models import NormalizedItem, Story, TrendSnapshot
from app.services.tokenization import fingerprint, tokenize
from app.services.trends import (
    TREND_LOCK_KEY,
    ScoreResult,
    SourceEvidence,
    TrendEngine,
    calculate_scores,
    snapshot_bucket,
)
from tests.factories import (
    NOW,
    make_normalized_item,
    make_raw_item,
    make_snapshot,
    make_source,
    make_story,
)

pytestmark = pytest.mark.db


def _score(
    story: Story,
    evidence: SourceEvidence,
    previous: TrendSnapshot | None = None,
    *,
    now: datetime = NOW,
) -> ScoreResult:
    return calculate_scores(
        story,
        evidence,
        previous,
        now=now,
        recency_half_life_hours=18,
    )


def test_source_diversity_is_stronger_than_raw_popularity() -> None:
    diverse = make_story(
        first_seen_at=NOW - timedelta(hours=1),
        last_activity_at=NOW,
        items_count=4,
        engagement=100,
    )
    popular_single_source = make_story(
        first_seen_at=NOW - timedelta(hours=1),
        last_activity_at=NOW,
        items_count=1,
        engagement=2_000_000_000,
    )

    diverse_score = _score(diverse, SourceEvidence(4, 4, 1.2))
    popular_score = _score(popular_single_source, SourceEvidence(1, 1, 1.0))

    assert diverse_score.trend_score > popular_score.trend_score
    assert diverse_score.components.source_diversity == 1.0
    assert popular_score.components.engagement == 1.0


def test_new_items_and_sources_raise_the_rising_score() -> None:
    story = make_story(
        first_seen_at=NOW - timedelta(hours=4),
        last_activity_at=NOW,
        items_count=4,
        sources_count=3,
        engagement=500,
    )
    growing_previous = make_snapshot(
        story,
        score=45,
        items_count=1,
        sources_count=1,
        calculated_at=NOW - timedelta(hours=1),
    )
    stagnant_previous = make_snapshot(
        story,
        score=45,
        items_count=4,
        sources_count=3,
        calculated_at=NOW - timedelta(hours=1),
    )

    growing = _score(story, SourceEvidence(3, 3, 1.0), growing_previous)
    stagnant = _score(story, SourceEvidence(3, 3, 1.0), stagnant_previous)

    assert growing.rising_score > stagnant.rising_score
    assert growing.components.velocity > stagnant.components.velocity
    assert growing.components.source_growth > stagnant.components.source_growth


def test_recency_and_source_weight_affect_but_do_not_escape_the_range() -> None:
    fresh = make_story(
        first_seen_at=NOW - timedelta(hours=2),
        last_activity_at=NOW,
        items_count=2,
        engagement=100,
    )
    stale = make_story(
        first_seen_at=NOW - timedelta(days=3),
        last_activity_at=NOW - timedelta(days=2),
        items_count=2,
        engagement=100,
    )

    fresh_score = _score(fresh, SourceEvidence(2, 2, 1.5))
    stale_score = _score(stale, SourceEvidence(2, 2, 0.5))
    trusted_score = _score(fresh, SourceEvidence(2, 2, 2.0))
    neutral_score = _score(fresh, SourceEvidence(2, 2, 1.0))

    assert fresh_score.trend_score > stale_score.trend_score
    assert trusted_score.trend_score > neutral_score.trend_score
    assert 0 <= stale_score.trend_score <= 100
    assert 0 <= fresh_score.rising_score <= 100


def test_a_falling_story_becomes_cooling() -> None:
    story = make_story(
        first_seen_at=NOW - timedelta(days=3),
        last_activity_at=NOW - timedelta(days=2),
        items_count=3,
        engagement=100,
        status=StoryStatus.TRENDING,
    )
    previous = make_snapshot(
        story,
        score=80,
        items_count=3,
        sources_count=3,
        calculated_at=NOW - timedelta(hours=1),
    )

    result = _score(story, SourceEvidence(3, 3, 1.0), previous)

    assert result.trend_score < previous.score
    assert result.status == StoryStatus.COOLING


def test_an_old_singleton_is_not_labelled_new_on_its_first_calculation() -> None:
    story = make_story(
        first_seen_at=NOW - timedelta(days=5),
        last_activity_at=NOW - timedelta(days=5),
        items_count=1,
        engagement=0,
    )

    result = _score(story, SourceEvidence(1, 1, 1.0))

    assert result.status == StoryStatus.STABLE


def test_snapshot_bucket_is_stable_and_requires_an_aware_time() -> None:
    instant = NOW + timedelta(minutes=7, seconds=49)

    assert snapshot_bucket(instant, 300) == NOW + timedelta(minutes=5)
    with pytest.raises(ValueError, match="timezone-aware"):
        snapshot_bucket(instant.replace(tzinfo=None), 300)


async def _stored_story(
    session: AsyncSession,
    kinds: list[SourceKind],
    *,
    first_seen_at: datetime = NOW - timedelta(hours=1),
    last_activity_at: datetime = NOW,
) -> tuple[Story, list[NormalizedItem]]:
    story = make_story(
        first_seen_at=first_seen_at,
        last_activity_at=last_activity_at,
        items_count=len(kinds),
        sources_count=len(kinds),
        engagement=120 * len(kinds),
        trend_score=0,
        rising_score=0,
        status=StoryStatus.NEW,
    )
    session.add(story)
    items: list[NormalizedItem] = []
    for index, kind in enumerate(kinds):
        source = make_source(kind=kind, weight=1 + index / 10)
        raw = make_raw_item(
            source,
            external_id=f"trend-{index}",
            title="Python 3.14 released",
            published_at=last_activity_at,
        )
        item = make_normalized_item(
            raw,
            title="Python 3.14 released",
            title_fingerprint=fingerprint("Python 3.14 released"),
            title_tokens=tokenize("Python 3.14 released"),
            story_id=story.id,
            score=100,
            comments=20,
        )
        session.add_all([source, raw, item])
        items.append(item)
    await session.flush()
    return story, items


async def test_engine_persists_scores_transition_and_one_snapshot_per_bucket(
    session: AsyncSession, settings: Settings
) -> None:
    story, _items = await _stored_story(
        session,
        [SourceKind.SOCIAL, SourceKind.DEVELOPMENT, SourceKind.NEWS],
    )
    engine = TrendEngine(session, settings)

    first = await engine.calculate(now=NOW)
    first_status = story.status
    duplicate = await engine.calculate(now=NOW + timedelta(minutes=2))
    next_bucket = await engine.calculate(now=NOW + timedelta(minutes=5))
    snapshots = (
        await session.execute(
            select(func.count())
            .select_from(TrendSnapshot)
            .where(TrendSnapshot.story_id == story.id)
        )
    ).scalar_one()

    assert (first.scored, first.snapshots_created) == (1, 1)
    assert first.transitions[0].previous == StoryStatus.NEW
    assert first_status in {StoryStatus.RISING, StoryStatus.TRENDING}
    assert duplicate.skipped_current_bucket == 1
    assert next_bucket.scored == 1
    assert story.status != StoryStatus.COOLING
    assert snapshots == 2


async def test_snapshot_uses_actual_distinct_sources_not_a_stale_counter(
    session: AsyncSession, settings: Settings
) -> None:
    story, _items = await _stored_story(
        session,
        [SourceKind.SOCIAL, SourceKind.NEWS],
    )
    story.sources_count = 99

    await TrendEngine(session, settings).calculate(now=NOW)
    snapshot = (
        await session.execute(
            select(TrendSnapshot).where(TrendSnapshot.story_id == story.id)
        )
    ).scalar_one()

    assert snapshot.sources_count == 2


async def test_engine_reports_when_the_active_story_batch_is_clipped(
    session: AsyncSession, settings: Settings
) -> None:
    await _stored_story(session, [SourceKind.SOCIAL])
    await _stored_story(session, [SourceKind.NEWS])
    bounded = settings.model_copy(update={"trend_max_stories_per_run": 1})

    report = await TrendEngine(session, bounded).calculate(now=NOW)

    assert report.considered == 1
    assert report.truncated is True


async def test_old_cooling_stories_leave_the_active_working_set(
    session: AsyncSession, settings: Settings
) -> None:
    story, _items = await _stored_story(
        session,
        [SourceKind.SOCIAL],
        first_seen_at=NOW - timedelta(days=10),
        last_activity_at=NOW - timedelta(days=9),
    )
    story.status = StoryStatus.COOLING

    report = await TrendEngine(session, settings).calculate(now=NOW)

    assert report.considered == 0


async def test_a_second_trend_engine_yields_instead_of_racing(
    database: Database, migrated_schema: None, settings: Settings
) -> None:
    del migrated_schema
    async with database.session() as first, database.session() as second:
        held = await first.execute(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": TREND_LOCK_KEY}
        )
        assert held.scalar_one() is True

        report = await TrendEngine(second, settings).calculate(now=NOW)

        assert report.considered == 0
        await first.rollback()
        await second.rollback()
