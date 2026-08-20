"""Domain model persistence: creation, relationships, constraints and the
queries the API will actually run.

Requires a live PostgreSQL instance: the schema relies on JSONB, text arrays
and CHECK constraints, so exercising it anywhere else would test a different
database than the one that ships.

Every read-back goes through :func:`reload`, which detaches the identity map
first. Without that, ``session.get`` hands back the very object the test put
in and the assertion proves nothing about what PostgreSQL stored.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, InvalidRequestError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload, undefer

from app.database.base import Base
from app.domain.enums import ItemType, SourceKind, StoryStatus
from app.domain.limits import MAX_TITLE_LENGTH, MAX_TITLE_TOKENS, MAX_TOKEN_LENGTH
from app.domain.models import NormalizedItem, RawItem, Source, Story, StoryTopic, TrendSnapshot
from tests.factories import (
    NOW,
    link_topic,
    make_normalized_item,
    make_raw_item,
    make_snapshot,
    make_source,
    make_story,
    make_topic,
)

pytestmark = pytest.mark.db

async def reload[ModelT: Base](session: AsyncSession, model: type[ModelT], pk: uuid.UUID) -> ModelT:
    """Read a row back from PostgreSQL, bypassing the identity map."""
    session.expunge_all()
    instance = await session.get(model, pk)
    assert instance is not None
    return instance


# --------------------------------------------------------------------------
# Creation and relationships
# --------------------------------------------------------------------------


async def test_source_round_trips_with_its_jsonb_config(session: AsyncSession) -> None:
    source = make_source("t-lwn", kind=SourceKind.NEWS, collector="rss", config={"url": "https://l"})
    session.add(source)
    await session.commit()

    stored = await reload(session, Source, source.id)

    assert stored.kind is SourceKind.NEWS
    assert stored.config == {"url": "https://l"}
    assert stored.created_at is not None


async def test_enum_is_stored_as_its_value_not_its_name(session: AsyncSession) -> None:
    """The database must agree with the wire format the API returns."""
    source = make_source("t-bluesky", kind=SourceKind.SOCIAL)
    session.add(source)
    await session.commit()

    result = await session.execute(
        select(Source.__table__.c.kind).where(Source.__table__.c.id == source.id)
    )

    assert result.scalar_one() == "social"


async def test_raw_item_links_to_its_source_and_normalized_form(session: AsyncSession) -> None:
    source = make_source("t-hackernews")
    raw = make_raw_item(source)
    session.add_all([source, raw, make_normalized_item(raw)])
    await session.commit()
    session.expunge_all()

    result = await session.execute(
        select(RawItem)
        .options(selectinload(RawItem.normalized), selectinload(RawItem.source))
        .where(RawItem.id == raw.id)
    )
    stored = result.scalar_one()

    assert stored.source.slug == "t-hackernews"
    assert stored.normalized is not None
    assert stored.normalized.title_tokens == ["python", "314", "released"]


async def test_story_aggregates_items_from_several_sources(session: AsyncSession) -> None:
    story = make_story()
    session.add(story)
    for index, slug in enumerate(["t-hn", "t-lwn", "t-github"]):
        source = make_source(slug, kind=SourceKind.NEWS)
        raw = make_raw_item(source, external_id=str(index))
        session.add_all([source, raw, make_normalized_item(raw, story=story)])
    await session.commit()

    result = await session.execute(
        select(
            func.count(NormalizedItem.id), func.count(func.distinct(NormalizedItem.source_id))
        ).where(NormalizedItem.story_id == story.id)
    )

    assert result.one() == (3, 3)


async def test_topics_are_attached_with_a_confidence(session: AsyncSession) -> None:
    story = make_story()
    session.add_all(
        [
            story,
            link_topic(story, make_topic("test-artificial-intelligence"), confidence=0.9),
            link_topic(story, make_topic("test-open-source"), confidence=0.3),
        ]
    )
    await session.commit()
    session.expunge_all()

    result = await session.execute(
        select(StoryTopic)
        .options(selectinload(StoryTopic.topic))
        .where(StoryTopic.story_id == story.id)
    )
    links = {link.topic.slug: link.confidence for link in result.scalars()}

    assert links == {"test-artificial-intelligence": 0.9, "test-open-source": 0.3}


async def test_topics_appended_through_the_proxy_are_persisted(session: AsyncSession) -> None:
    """The convenience path must write real association rows, not drop them."""
    story = make_story()
    story.topics.append(make_topic("test-cloud"))
    session.add(story)
    await session.commit()

    result = await session.execute(
        select(func.count()).select_from(StoryTopic).where(StoryTopic.story_id == story.id)
    )

    assert result.scalar_one() == 1


# --------------------------------------------------------------------------
# Constraints
# --------------------------------------------------------------------------


async def test_the_same_external_id_cannot_be_ingested_twice(session: AsyncSession) -> None:
    """The idempotency guarantee the whole ingest path leans on."""
    source = make_source()
    session.add_all([source, make_raw_item(source, external_id="42")])
    await session.commit()

    session.add(make_raw_item(source, external_id="42"))
    with pytest.raises(IntegrityError, match="uq_raw_items_source_id_external_id"):
        await session.commit()


async def test_the_same_external_id_is_allowed_for_a_different_source(
    session: AsyncSession,
) -> None:
    hn, github = make_source(), make_source(collector="github")
    session.add_all(
        [hn, github, make_raw_item(hn, external_id="42"), make_raw_item(github, external_id="42")]
    )

    await session.commit()  # must not raise


async def test_source_slug_is_unique(session: AsyncSession) -> None:
    session.add_all([make_source("t-duplicate"), make_source("t-duplicate")])

    with pytest.raises(IntegrityError, match="uq_sources_slug"):
        await session.commit()


async def test_a_raw_item_can_only_have_one_normalized_form(session: AsyncSession) -> None:
    source = make_source()
    raw = make_raw_item(source)
    session.add_all([source, raw, make_normalized_item(raw)])
    await session.commit()

    session.add(make_normalized_item(raw))
    with pytest.raises(IntegrityError, match="uq_normalized_items_raw_item_id"):
        await session.commit()


@pytest.mark.parametrize("score", [-1.0, 100.1])
async def test_trend_score_must_stay_within_the_documented_range(
    session: AsyncSession, score: float
) -> None:
    session.add(make_story(trend_score=score))

    with pytest.raises(IntegrityError, match="ck_stories_trend_score_range"):
        await session.commit()


async def test_last_activity_cannot_precede_first_appearance(session: AsyncSession) -> None:
    session.add(make_story(first_seen_at=NOW, last_activity_at=NOW - timedelta(hours=1)))

    with pytest.raises(IntegrityError, match="ck_stories_activity_after_first_seen"):
        await session.commit()


async def test_negative_engagement_metrics_are_rejected(session: AsyncSession) -> None:
    source = make_source()
    raw = make_raw_item(source)
    session.add_all([source, raw, make_normalized_item(raw, comments=-5)])

    with pytest.raises(IntegrityError, match="ck_normalized_items_metrics_non_negative"):
        await session.commit()


async def test_source_weight_must_be_positive(session: AsyncSession) -> None:
    session.add(make_source(weight=0.0))

    with pytest.raises(IntegrityError, match="ck_sources_weight_in_range"):
        await session.commit()


async def test_topic_confidence_outside_zero_to_one_is_rejected(session: AsyncSession) -> None:
    story = make_story()
    session.add_all([story, link_topic(story, make_topic("test-linux"), confidence=1.5)])

    with pytest.raises(IntegrityError, match="ck_story_topics_confidence_range"):
        await session.commit()


async def test_an_unknown_enum_value_is_refused_by_the_orm(session: AsyncSession) -> None:
    session.add(make_source(kind="podcast"))

    with pytest.raises(StatementError, match="not among the defined enum values"):
        await session.commit()


async def test_an_unknown_enum_value_is_also_refused_by_the_database(
    session: AsyncSession,
) -> None:
    """The ORM guard is bypassed by bulk inserts, COPY and data migrations."""
    with pytest.raises(IntegrityError, match="ck_sources_sourcekind"):
        await session.execute(
            text(
                "INSERT INTO sources (id, slug, name, kind, collector) "
                "VALUES (gen_random_uuid(), 'x', 'X', 'podcast', 'rss')"
            )
        )
        await session.commit()


@pytest.mark.parametrize(
    "url", ["javascript:alert(1)", "file:///etc/passwd", "gopher://internal/"]
)
async def test_non_http_urls_are_rejected(session: AsyncSession, url: str) -> None:
    """`javascript:` is stored XSS; `file:`/`gopher:` are how SSRF arrives."""
    source = make_source()
    session.add_all([source, make_raw_item(source, url=url)])

    with pytest.raises(IntegrityError, match="ck_raw_items_url_is_http"):
        await session.commit()


# --------------------------------------------------------------------------
# Hostile payloads
# --------------------------------------------------------------------------


async def test_oversized_text_is_truncated_before_it_reaches_the_driver(
    session: AsyncSession,
) -> None:
    """A 50 MB title must not be materialized, shipped, and then abort the batch."""
    source = make_source()
    raw = make_raw_item(source, title="A" * 5_000_000, author="B" * 100_000)

    assert len(raw.title or "") == MAX_TITLE_LENGTH

    session.add_all([source, raw])
    await session.commit()  # must not raise

    stored = await reload(session, RawItem, raw.id)
    assert len(stored.title or "") == MAX_TITLE_LENGTH


async def test_token_lists_are_bounded_in_count_and_element_length(
    session: AsyncSession,
) -> None:
    """Each token costs a GIN index entry; an unbounded list is an index bomb."""
    source = make_source()
    raw = make_raw_item(source)
    item = make_normalized_item(raw, title_tokens=["x" * 500] * 10_000)

    assert len(item.title_tokens) == MAX_TITLE_TOKENS
    assert all(len(token) == MAX_TOKEN_LENGTH for token in item.title_tokens)

    session.add_all([source, raw, item])
    await session.commit()  # must not raise


async def test_the_database_also_bounds_the_token_array(session: AsyncSession) -> None:
    """Defence in depth: the ORM guard does not cover bulk inserts."""
    source = make_source()
    raw = make_raw_item(source)
    session.add_all([source, raw])
    await session.commit()

    with pytest.raises(IntegrityError, match="ck_normalized_items_title_tokens_bounded"):
        await session.execute(
            text(
                "INSERT INTO normalized_items "
                "(id, raw_item_id, source_id, item_type, title, title_fingerprint, "
                " title_tokens, published_at) "
                "VALUES (gen_random_uuid(), :raw, :src, 'article', 't', 't', "
                "        array_fill('x'::varchar, ARRAY[100]), now())"
            ),
            {"raw": raw.id, "src": source.id},
        )
        await session.commit()


async def test_raw_metadata_is_not_loaded_unless_asked_for(session: AsyncSession) -> None:
    """Internal metadata must be an explicit opt-in, never an accidental include."""
    source = make_source()
    raw = make_raw_item(source, raw_metadata={"points": 120, "internal": "secret"})
    session.add_all([source, raw])
    await session.commit()
    session.expunge_all()

    lazy = await session.get(RawItem, raw.id)
    assert lazy is not None
    assert "raw_metadata" not in lazy.__dict__

    session.expunge_all()
    result = await session.execute(
        select(RawItem).options(undefer(RawItem.raw_metadata)).where(RawItem.id == raw.id)
    )
    assert result.scalar_one().raw_metadata == {"points": 120, "internal": "secret"}


# --------------------------------------------------------------------------
# Deletion behaviour
# --------------------------------------------------------------------------


async def test_deleting_a_story_keeps_its_items(session: AsyncSession) -> None:
    """Stories are a derived grouping; losing one must not lose collected data."""
    source, story = make_source(), make_story()
    raw = make_raw_item(source)
    item = make_normalized_item(raw, story=story)
    session.add_all([source, story, raw, item])
    await session.commit()

    await session.delete(story)
    await session.commit()

    stored = await reload(session, NormalizedItem, item.id)
    assert stored.story_id is None


async def test_deleting_a_story_removes_its_snapshots(session: AsyncSession) -> None:
    story = make_story()
    session.add_all([story, make_snapshot(story)])
    await session.commit()

    await session.delete(story)
    await session.commit()

    remaining = await session.execute(
        select(func.count()).select_from(TrendSnapshot).where(TrendSnapshot.story_id == story.id)
    )
    assert remaining.scalar_one() == 0


async def test_deleting_a_source_removes_the_items_it_produced(session: AsyncSession) -> None:
    source = make_source()
    raw = make_raw_item(source)
    item = make_normalized_item(raw)
    session.add_all([source, raw, item])
    await session.commit()

    await session.delete(source)
    await session.commit()
    session.expunge_all()

    assert await session.get(RawItem, raw.id) is None
    assert await session.get(NormalizedItem, item.id) is None


# --------------------------------------------------------------------------
# The queries the API and the pipeline are built on
# --------------------------------------------------------------------------


async def test_trending_query_orders_by_score_and_filters_by_status(
    session: AsyncSession,
) -> None:
    stories = [
        make_story(title="low", trend_score=10.0, status=StoryStatus.STABLE),
        make_story(title="high", trend_score=90.0, status=StoryStatus.TRENDING),
        make_story(title="mid", trend_score=55.0, status=StoryStatus.TRENDING),
    ]
    session.add_all(stories)
    await session.commit()

    result = await session.execute(
        select(Story.title)
        .where(Story.status == StoryStatus.TRENDING, Story.id.in_([s.id for s in stories]))
        .order_by(Story.trend_score.desc())
    )

    assert list(result.scalars()) == ["high", "mid"]


async def test_rising_query_is_independent_of_the_absolute_score(
    session: AsyncSession,
) -> None:
    stories = [
        make_story(title="big but flat", trend_score=92.0, rising_score=5.0),
        make_story(title="small but climbing", trend_score=50.0, rising_score=88.0),
    ]
    session.add_all(stories)
    await session.commit()

    result = await session.execute(
        select(Story.title)
        .where(Story.id.in_([s.id for s in stories]))
        .order_by(Story.rising_score.desc())
        .limit(1)
    )

    assert result.scalar_one() == "small but climbing"


async def test_snapshots_reconstruct_a_story_history_in_order(session: AsyncSession) -> None:
    story = make_story()
    session.add(story)
    for offset, score in enumerate([10.0, 25.0, 50.0]):
        session.add(make_snapshot(story, score, calculated_at=NOW + timedelta(hours=offset)))
    await session.commit()

    result = await session.execute(
        select(TrendSnapshot.score)
        .where(TrendSnapshot.story_id == story.id)
        .order_by(TrendSnapshot.calculated_at)
    )

    assert list(result.scalars()) == [10.0, 25.0, 50.0]


async def test_a_repeated_snapshot_for_the_same_instant_is_refused(
    session: AsyncSession,
) -> None:
    """A double-fired scheduler must not double the sample density."""
    story = make_story()
    session.add_all([story, make_snapshot(story, calculated_at=NOW)])
    await session.commit()

    session.add(make_snapshot(story, calculated_at=NOW))
    with pytest.raises(IntegrityError, match="uq_trend_snapshots_story_id_calculated_at"):
        await session.commit()


async def test_candidate_lookup_by_shared_title_tokens(session: AsyncSession) -> None:
    """The index-backed query that keeps deduplication out of O(n^2)."""
    source = make_source()
    session.add(source)
    for index, (title, tokens) in enumerate(
        [
            ("OpenAI releases Nova", ["openai", "releases", "nova"]),
            ("Rust 1.90 is out", ["rust", "190", "out"]),
            ("Nova AI model released by OpenAI", ["nova", "ai", "model", "released", "openai"]),
        ]
    ):
        raw = make_raw_item(source, external_id=str(index))
        session.add_all(
            [raw, make_normalized_item(raw, title=title, title_tokens=tokens, url_hash=None)]
        )
    await session.commit()

    result = await session.execute(
        select(NormalizedItem.title).where(
            NormalizedItem.source_id == source.id,
            NormalizedItem.title_tokens.overlap(["openai", "nova"]),
        )
    )

    assert set(result.scalars()) == {"OpenAI releases Nova", "Nova AI model released by OpenAI"}


async def test_lazy_loading_a_relationship_is_a_hard_error(session: AsyncSession) -> None:
    """Structural guard against N+1: eager loading is not optional here.

    Under asyncio a lazy load fails anyway, but with a greenlet traceback from
    deep inside the event loop. ``lazy="raise_on_sql"`` fails at the offending
    attribute access instead, naming the relationship.
    """
    source, story = make_source(), make_story()
    session.add_all([source, story])
    for index in range(3):
        raw = make_raw_item(source, external_id=str(index))
        session.add_all([raw, make_normalized_item(raw, story=story)])
    await session.commit()

    loaded = await reload(session, Story, story.id)
    with pytest.raises(InvalidRequestError, match="raise_on_sql"):
        _ = loaded.items

    session.expunge_all()
    result = await session.execute(
        select(Story).options(selectinload(Story.items)).where(Story.id == story.id)
    )
    assert len(result.scalar_one().items) == 3


async def test_unnormalized_raw_items_are_findable(session: AsyncSession) -> None:
    """The normalization work queue, served by the partial index."""
    source = make_source()
    done = make_raw_item(source, external_id="done", normalized_at=NOW)
    pending = make_raw_item(source, external_id="pending")
    session.add_all([source, done, pending])
    await session.commit()

    result = await session.execute(
        select(RawItem.external_id).where(
            RawItem.source_id == source.id, RawItem.normalized_at.is_(None)
        )
    )

    assert list(result.scalars()) == ["pending"]


async def test_unclustered_items_are_findable(session: AsyncSession) -> None:
    """The clustering work queue: normalized items not yet assigned to a story."""
    source, story = make_source(), make_story()
    session.add_all([source, story])
    clustered_raw = make_raw_item(source, external_id="clustered")
    orphan_raw = make_raw_item(source, external_id="orphan")
    session.add_all(
        [
            clustered_raw,
            orphan_raw,
            make_normalized_item(clustered_raw, story=story),
            make_normalized_item(orphan_raw, title="Unclustered"),
        ]
    )
    await session.commit()

    result = await session.execute(
        select(NormalizedItem.title).where(
            NormalizedItem.source_id == source.id, NormalizedItem.story_id.is_(None)
        )
    )

    assert list(result.scalars()) == ["Unclustered"]


async def test_item_type_survives_the_round_trip(session: AsyncSession) -> None:
    source = make_source(collector="github", kind=SourceKind.DEVELOPMENT)
    raw = make_raw_item(source, item_type=ItemType.RELEASE)
    session.add_all([source, raw])
    await session.commit()

    stored = await reload(session, RawItem, raw.id)

    assert stored.item_type is ItemType.RELEASE
