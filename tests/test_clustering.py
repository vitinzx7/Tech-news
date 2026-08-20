"""Incremental story clustering against the real PostgreSQL schema."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.database.session import Database
from app.domain.models import NormalizedItem, Source, Story, StoryTopic, Topic
from app.services.clustering import (
    CLUSTERING_LOCK_KEY,
    StoryClusteringService,
    item_engagement,
    representative_title,
)
from app.services.tokenization import fingerprint, tokenize
from app.services.topics import TOPIC_RULES
from tests.factories import NOW, make_normalized_item, make_raw_item, make_source

pytestmark = pytest.mark.db


async def _source(session: AsyncSession) -> Source:
    source = make_source()
    session.add(source)
    await session.flush()
    return source


async def _item(
    session: AsyncSession,
    source: Source,
    marker: str,
    title: str,
    *,
    published_at: datetime = NOW,
    score: int | None = 100,
    comments: int | None = 20,
) -> NormalizedItem:
    raw = make_raw_item(
        source,
        external_id=marker,
        title=title,
        url=f"https://example.test/{source.slug}/{marker}",
        published_at=published_at,
    )
    item = make_normalized_item(
        raw,
        title=title,
        title_fingerprint=fingerprint(title),
        title_tokens=tokenize(title),
        url=f"https://example.test/{source.slug}/{marker}",
        url_hash=fingerprint(f"{source.slug} {marker}"),
        published_at=published_at,
        score=score,
        comments=comments,
    )
    session.add_all([raw, item])
    await session.flush()
    return item


async def _story_ids(session: AsyncSession, items: list[NormalizedItem]) -> set[uuid.UUID]:
    rows = await session.execute(
        select(NormalizedItem.story_id).where(
            NormalizedItem.id.in_([item.id for item in items])
        )
    )
    return {story_id for story_id in rows.scalars() if story_id is not None}


async def test_same_event_from_different_sources_becomes_one_story(
    session: AsyncSession, settings: Settings
) -> None:
    sources = [await _source(session) for _ in range(3)]
    titles = [
        "Python 3.14 released",
        "Python 3.14 is now available",
        "Python 3.14 launch announced",
    ]
    items = [
        await _item(session, source, str(index), title, published_at=NOW + timedelta(hours=index))
        for index, (source, title) in enumerate(zip(sources, titles, strict=True))
    ]

    report = await StoryClusteringService(session, settings).cluster_pending(10)
    story_id = (await _story_ids(session, items)).pop()
    story = await session.get(Story, story_id)

    assert story is not None
    assert (report.assigned, report.stories_created, report.stories_updated) == (3, 1, 2)
    assert report.created_story_ids == [story.id]
    assert report.updated_story_ids == [story.id]
    assert (story.items_count, story.sources_count) == (3, 3)
    assert story.first_seen_at == NOW
    assert story.last_activity_at == NOW + timedelta(hours=2)
    assert story.engagement == sum(item_engagement(item) for item in items)


async def test_similar_but_different_releases_stay_separate(
    session: AsyncSession, settings: Settings
) -> None:
    first_source = await _source(session)
    second_source = await _source(session)
    items = [
        await _item(session, first_source, "one", "Python 3.14 released"),
        await _item(session, second_source, "two", "Python 3.13 released"),
    ]

    await StoryClusteringService(session, settings).cluster_pending(10)

    assert len(await _story_ids(session, items)) == 2


async def test_a_shared_url_groups_headlines_with_no_words_in_common(
    session: AsyncSession, settings: Settings
) -> None:
    first_source = await _source(session)
    second_source = await _source(session)
    first = await _item(session, first_source, "url-one", "Python release announced")
    second = await _item(session, second_source, "url-two", "The future has arrived")
    second.url_hash = first.url_hash

    await StoryClusteringService(session, settings).cluster_pending(10)

    assert len(await _story_ids(session, [first, second])) == 1


async def test_processing_order_does_not_change_the_story_shape(
    session: AsyncSession, settings: Settings
) -> None:
    titles = [
        "Python 3.14 released",
        "Python 3.14 is now available",
        "Python 3.14 launch announced",
    ]
    first_sources = [await _source(session) for _ in titles]
    second_sources = [await _source(session) for _ in titles]
    first = [
        await _item(
            session,
            source,
            f"first-{index}",
            title,
            published_at=NOW + timedelta(hours=index),
        )
        for index, (source, title) in enumerate(zip(first_sources, titles, strict=True))
    ]
    later = NOW + timedelta(days=10)
    second = [
        await _item(
            session,
            source,
            f"second-{index}",
            title,
            published_at=later + timedelta(hours=len(titles) - index),
        )
        for index, (source, title) in enumerate(zip(second_sources, titles, strict=True))
    ]

    await StoryClusteringService(session, settings).cluster_pending(10)
    first_story = await session.get(Story, (await _story_ids(session, first)).pop())
    second_story = await session.get(Story, (await _story_ids(session, second)).pop())

    assert first_story is not None and second_story is not None
    assert (first_story.title, first_story.title_tokens) == (
        second_story.title,
        second_story.title_tokens,
    )
    assert (first_story.items_count, first_story.sources_count) == (3, 3)
    assert (second_story.items_count, second_story.sources_count) == (3, 3)


async def test_an_existing_story_accepts_a_later_item(
    session: AsyncSession, settings: Settings
) -> None:
    first_source = await _source(session)
    second_source = await _source(session)
    first = await _item(session, first_source, "first", "Rust 1.90 released")
    service = StoryClusteringService(session, settings)

    await service.cluster_pending(10)
    story_id = first.story_id
    second = await _item(
        session,
        second_source,
        "second",
        "Rust 1.90 is now available",
        published_at=NOW + timedelta(hours=6),
    )
    report = await service.cluster_pending(10)

    assert second.story_id == story_id
    assert (report.stories_created, report.stories_updated) == (0, 1)
    assert report.created_story_ids == []
    assert report.updated_story_ids == [story_id]


async def test_an_old_item_does_not_join_a_current_story(
    session: AsyncSession, settings: Settings
) -> None:
    first_source = await _source(session)
    second_source = await _source(session)
    items = [
        await _item(session, first_source, "old", "Linux 7.0 released"),
        await _item(
            session,
            second_source,
            "new",
            "Linux 7.0 released",
            published_at=NOW + timedelta(days=10),
        ),
    ]

    await StoryClusteringService(session, settings).cluster_pending(10)

    assert len(await _story_ids(session, items)) == 2


async def test_multiple_topics_are_persisted_on_the_story(
    session: AsyncSession, settings: Settings
) -> None:
    source = await _source(session)
    item = await _item(session, source, "topics", "OpenAI fixes critical CVE in Python SDK")

    await StoryClusteringService(session, settings).cluster_pending(10)
    rows = await session.execute(
        select(Topic.slug)
        .join(StoryTopic, StoryTopic.topic_id == Topic.id)
        .where(StoryTopic.story_id == item.story_id)
    )

    assert set(rows.scalars()) == {
        "artificial-intelligence",
        "cybersecurity",
        "programming",
    }


async def test_an_item_without_tokens_cannot_break_the_batch(
    session: AsyncSession, settings: Settings
) -> None:
    source = await _source(session)
    strange = await _item(session, source, "strange", "the and or")
    ordinary = await _item(session, source, "ordinary", "Python 3.14 released")

    report = await StoryClusteringService(session, settings).cluster_pending(10)

    assert report.assigned == 2
    assert strange.story_id is not None
    assert ordinary.story_id is not None


async def test_valid_item_metrics_cannot_overflow_story_engagement(
    session: AsyncSession, settings: Settings
) -> None:
    source = await _source(session)
    item = await _item(
        session,
        source,
        "large-metrics",
        "Python 3.14 released",
        score=2_000_000_000,
        comments=2_000_000_000,
    )

    await StoryClusteringService(session, settings).cluster_pending(10)
    story = await session.get(Story, item.story_id)

    assert story is not None
    assert story.engagement == 4_000_000_000


async def test_candidate_work_is_capped_and_reported(
    session: AsyncSession, settings: Settings
) -> None:
    for index in range(3):
        story = Story(
            title=f"Python project {index}",
            title_tokens=["python", "project", str(index)],
            first_seen_at=NOW,
            last_activity_at=NOW,
            items_count=0,
            sources_count=0,
            engagement=0,
        )
        session.add(story)
    source = await _source(session)
    await _item(session, source, "bounded", "Python project released")
    await session.flush()
    bounded = settings.model_copy(update={"clustering_max_candidates": 1})

    report = await StoryClusteringService(session, bounded).cluster_pending(1)

    assert report.candidate_sets_truncated == 1


async def test_a_second_clusterer_yields_instead_of_racing(
    database: Database, migrated_schema: None, settings: Settings
) -> None:
    del migrated_schema
    async with database.session() as first, database.session() as second:
        held = await first.execute(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": CLUSTERING_LOCK_KEY}
        )
        assert held.scalar_one() is True

        report = await StoryClusteringService(second, settings).cluster_pending(10)

        assert report.processed == 0
        await first.rollback()
        await second.rollback()


def test_representative_title_is_order_independent() -> None:
    left = ("Python released", ["python", "released"])
    right = ("Python 3.14 is now available", ["python", "3.14", "available"])

    assert representative_title(*left, *right) == representative_title(*right, *left)


async def test_the_seeded_catalogue_matches_the_classifier(
    session: AsyncSession,
) -> None:
    expected = {rule.slug for rule in TOPIC_RULES}
    rows = await session.execute(select(Topic.slug).where(Topic.slug.in_(expected)))

    assert set(rows.scalars()) == expected
