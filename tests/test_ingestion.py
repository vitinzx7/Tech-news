"""The ingest pipeline end to end: store, then normalize.

Requires PostgreSQL. The behaviour being tested -- ``ON CONFLICT DO NOTHING``,
``FOR UPDATE SKIP LOCKED``, array overlap -- only exists in the real database,
so testing it anywhere else would test something other than what ships.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.database.session import Database
from app.domain.models import NormalizedItem, RawItem, Source
from app.services.deduplication import Signature, find_candidates
from app.services.ingestion import (
    NORMALIZATION_LOCK_KEY,
    IngestionService,
    NormalizationReport,
)
from app.services.tokenization import fingerprint, tokenize
from tests.factories import NOW, make_raw_item, make_source

pytestmark = pytest.mark.db


@pytest.fixture
async def source(session: AsyncSession) -> Source:
    row = make_source("t-ingest")
    session.add(row)
    await session.flush()
    return row


@pytest.fixture
def service(session: AsyncSession, settings: Settings) -> IngestionService:
    return IngestionService(session, settings)


async def count(session: AsyncSession, model: type[RawItem] | type[NormalizedItem]) -> int:
    return (await session.execute(select(func.count()).select_from(model))).scalar_one()


# --------------------------------------------------------------------------
# Storing what was collected
# --------------------------------------------------------------------------


async def test_collected_items_are_stored(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    items = [make_raw_item(source, external_id=str(index)) for index in range(3)]

    report = await service.store(items)

    assert (report.received, report.stored, report.already_known) == (3, 3, 0)
    assert await count(session, RawItem) == 3


async def test_re_polling_a_source_stores_nothing_new(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    """Sources are polled on a timer; seeing the same items again is normal."""
    first_poll = [make_raw_item(source, external_id=str(index)) for index in range(3)]
    await service.store(first_poll)

    second_poll = [make_raw_item(source, external_id=str(index)) for index in range(3)]
    report = await service.store(second_poll)

    assert (report.stored, report.already_known) == (0, 3)
    assert await count(session, RawItem) == 3


async def test_a_repeat_in_a_batch_does_not_lose_the_new_items(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    """One conflict must not abort the transaction the whole batch travels in."""
    await service.store([make_raw_item(source, external_id="known")])

    report = await service.store(
        [
            make_raw_item(source, external_id="known"),
            make_raw_item(source, external_id="fresh-1"),
            make_raw_item(source, external_id="fresh-2"),
        ]
    )

    assert (report.stored, report.already_known) == (2, 1)
    assert await count(session, RawItem) == 3


async def test_two_sources_may_share_an_external_id(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    other = make_source("t-ingest-other")
    session.add(other)
    await session.flush()

    report = await service.store(
        [make_raw_item(source, external_id="42"), make_raw_item(other, external_id="42")]
    )

    assert report.stored == 2


async def test_storing_nothing_is_not_an_error(service: IngestionService) -> None:
    assert (await service.store([])).received == 0


# --------------------------------------------------------------------------
# Normalizing the queue
# --------------------------------------------------------------------------


async def test_pending_items_are_normalized(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    await service.store([make_raw_item(source, external_id="1")])

    report = await service.normalize_pending(limit=10)

    assert (report.processed, report.created) == (1, 1)
    stored = (await session.execute(select(NormalizedItem))).scalar_one()
    assert stored.title_fingerprint == "headline 1"
    assert stored.url_hash is not None


async def test_normalization_report_is_safe_when_info_logging_is_enabled(
    service: IngestionService,
    source: Source,
) -> None:
    await service.store([make_raw_item(source, external_id="logged")])
    logger = logging.getLogger("app.services.ingestion")
    previous_level = logger.level
    logger.setLevel(logging.INFO)
    try:
        report = await service.normalize_pending(limit=10)
    finally:
        logger.setLevel(previous_level)

    assert report.created == 1


async def test_normalized_items_leave_the_queue(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    await service.store([make_raw_item(source, external_id="1")])
    await service.normalize_pending(limit=10)

    assert (await service.normalize_pending(limit=10)).processed == 0

    raw = (await session.execute(select(RawItem))).scalar_one()
    assert raw.normalized_at is not None


async def test_an_unusable_item_also_leaves_the_queue(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    """Otherwise it is re-read on every cycle, forever."""
    await service.store([make_raw_item(source, external_id="1", title=None)])

    report = await service.normalize_pending(limit=10)

    assert (report.processed, report.created, report.unusable) == (1, 0, 1)
    assert await count(session, NormalizedItem) == 0
    assert (await service.normalize_pending(limit=10)).processed == 0


async def test_the_batch_size_is_respected(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    await service.store(
        [make_raw_item(source, external_id=str(index)) for index in range(5)]
    )

    report = await service.normalize_pending(limit=2)

    assert (report.processed, report.created) == (2, 2)
    assert await count(session, NormalizedItem) == 2


async def test_the_oldest_items_are_normalized_first(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    """Both must be pending at once, or the ordering is never exercised."""
    await service.store(
        [
            make_raw_item(source, external_id="newer", title="Newer item"),
            make_raw_item(source, external_id="older", title="Older item"),
        ]
    )
    # collected_at defaults to now(), which is *transaction* time and
    # therefore identical for both rows; set it explicitly so there is an
    # order to test.
    await session.execute(
        update(RawItem)
        .where(RawItem.external_id == "older")
        .values(collected_at=NOW - timedelta(hours=1))
    )
    await session.execute(
        update(RawItem).where(RawItem.external_id == "newer").values(collected_at=NOW)
    )

    report = await service.normalize_pending(limit=1)

    assert report.created == 1
    normalized = (await session.execute(select(NormalizedItem.title))).scalars().all()
    assert list(normalized) == ["Older item"]


# --------------------------------------------------------------------------
# What deduplication does, and what it must never do
# --------------------------------------------------------------------------


async def test_one_source_republishing_a_page_is_stored_once(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    """A feed reissuing an entry under a new GUID is not a second story."""
    await service.store(
        [
            make_raw_item(source, external_id="guid-1", url="https://example.test/a"),
            make_raw_item(
                source, external_id="guid-2", url="https://example.test/a?utm_source=x"
            ),
        ]
    )

    report = await service.normalize_pending(limit=10)

    assert (report.processed, report.created, report.repeats) == (2, 1, 1)
    assert await count(session, NormalizedItem) == 1


async def test_two_sources_reporting_one_story_are_both_kept(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    """This is the signal the product exists to measure; collapsing it is fatal."""
    lwn = make_source("t-ingest-lwn")
    session.add(lwn)
    await session.flush()

    await service.store(
        [
            make_raw_item(source, external_id="hn-1", url="https://example.test/rust-1-90"),
            make_raw_item(lwn, external_id="lwn-1", url="https://example.test/rust-1-90"),
        ]
    )

    report = await service.normalize_pending(limit=10)

    assert (report.created, report.repeats) == (2, 0)
    sources = await session.execute(
        select(func.count(func.distinct(NormalizedItem.source_id)))
    )
    assert sources.scalar_one() == 2


async def test_the_same_headline_republished_much_later_is_a_new_item(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    """The dedup window is what stops an annual post folding into last year's."""
    long_ago = NOW - timedelta(days=365)
    headline = "The annual state of the ecosystem"
    await service.store(
        [
            make_raw_item(
                source, external_id="old", url=None, title=headline, published_at=long_ago
            ),
            make_raw_item(source, external_id="new", url=None, title=headline, published_at=NOW),
        ]
    )

    report = await service.normalize_pending(limit=10)

    assert (report.created, report.repeats) == (2, 0)


async def test_the_same_headline_republished_within_the_window_is_one_item(
    service: IngestionService, source: Source
) -> None:
    """The other side of the window: the check must still fire inside it."""
    headline = "The annual state of the ecosystem"
    await service.store(
        [
            make_raw_item(
                source,
                external_id="a",
                url=None,
                title=headline,
                published_at=NOW - timedelta(hours=1),
            ),
            make_raw_item(source, external_id="b", url=None, title=headline, published_at=NOW),
        ]
    )

    report = await service.normalize_pending(limit=10)

    assert (report.created, report.repeats) == (1, 1)


async def test_normalization_batches_exact_duplicate_lookup(
    service: IngestionService,
    source: Source,
    database: Database,
) -> None:
    await service.store(
        [
            make_raw_item(source, external_id=f"batch-{index}", url=None)
            for index in range(40)
        ]
    )
    statements: list[str] = []

    def capture(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        statements.append(statement)

    event.listen(database.engine.sync_engine, "before_cursor_execute", capture)
    try:
        report = await service.normalize_pending(limit=40)
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", capture)

    duplicate_reads = [
        statement
        for statement in statements
        if "FROM normalized_items" in statement
        and "normalized_items.source_id" in statement
    ]
    assert report.created == 40
    assert len(duplicate_reads) == 1


# --------------------------------------------------------------------------
# The pipeline as a whole
# --------------------------------------------------------------------------


async def test_collect_store_normalize_produces_queryable_items(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    """The full block-4 path, with the queries the later blocks will run."""
    await service.store(
        [
            make_raw_item(
                source,
                external_id="1",
                title="OpenAI releases Nova",
                url="https://example.test/nova",
                published_at=NOW,
                raw_metadata={"score": 300, "comments": 120},
            ),
            make_raw_item(
                source,
                external_id="2",
                title="Rust 1.90.0 released",
                url="https://example.test/rust",
                published_at=NOW,
                raw_metadata={"score": 200},
            ),
        ]
    )

    await service.normalize_pending(limit=10)

    # Clustering's work queue.
    unclustered = await session.execute(
        select(func.count()).select_from(NormalizedItem).where(NormalizedItem.story_id.is_(None))
    )
    assert unclustered.scalar_one() == 2

    # Deduplication's candidate lookup, served by the GIN index.
    candidates = await session.execute(
        select(NormalizedItem.title).where(NormalizedItem.title_tokens.overlap(["openai"]))
    )
    assert list(candidates.scalars()) == ["OpenAI releases Nova"]

    # Engagement, ready for the trend engine.
    engagement = await session.execute(
        select(func.sum(NormalizedItem.score)).where(NormalizedItem.source_id == source.id)
    )
    assert engagement.scalar_one() == 500


async def test_normalization_can_be_replayed_over_the_whole_corpus(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    """The reason raw and normalized are separate tables.

    Clearing the marker re-runs the corpus through the current cleaning rules
    without a single network request.
    """
    await service.store(
        [make_raw_item(source, external_id=str(index)) for index in range(3)]
    )
    await service.normalize_pending(limit=10)

    await session.execute(delete(NormalizedItem).where(NormalizedItem.source_id == source.id))
    await session.execute(
        update(RawItem).where(RawItem.source_id == source.id).values(normalized_at=None)
    )

    report = await service.normalize_pending(limit=10)

    assert (report.processed, report.created) == (3, 3)


async def test_a_hostile_item_does_not_poison_the_batch(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    """One item with an oversized title must not cost the whole poll."""
    await service.store(
        [
            make_raw_item(source, external_id="hostile", title="A" * 5_000_000),
            make_raw_item(source, external_id="normal", title="An ordinary headline"),
        ]
    )

    report = await service.normalize_pending(limit=10)

    assert report.created == 2
    assert await count(session, NormalizedItem) == 2


async def test_reports_carry_the_numbers_an_operator_needs(
    service: IngestionService, source: Source
) -> None:
    stored = await service.store(
        [make_raw_item(source, external_id=str(index)) for index in range(2)]
    )
    combined = stored + await service.store([make_raw_item(source, external_id="2")])

    assert (combined.received, combined.stored) == (3, 3)


async def test_normalized_timestamps_are_timezone_aware(
    service: IngestionService, session: AsyncSession, source: Source
) -> None:
    await service.store([make_raw_item(source, external_id="1", published_at=None)])
    await service.normalize_pending(limit=10)

    stored = (await session.execute(select(NormalizedItem))).scalar_one()

    assert stored.published_at.tzinfo is not None
    assert stored.published_at <= datetime.now(tz=UTC)


# --------------------------------------------------------------------------
# Candidate retrieval -- what block 5 will cluster from
# --------------------------------------------------------------------------


async def _store_normalized(
    service: IngestionService, session: AsyncSession, source: Source, titles: dict[str, str]
) -> None:
    await service.store(
        [
            make_raw_item(source, external_id=key, title=title, url=f"https://example.test/{key}")
            for key, title in titles.items()
        ]
    )
    await service.normalize_pending(limit=100)


async def test_candidates_are_found_by_shared_words_and_ranked(
    service: IngestionService, session: AsyncSession, source: Source, settings: Settings
) -> None:
    await _store_normalized(
        service,
        session,
        source,
        {
            "a": "OpenAI releases Nova",
            "b": "Nova AI model released by OpenAI",
            "c": "Rust 1.90 is out",
        },
    )

    found = await find_candidates(
        session,
        Signature(
            fingerprint("OpenAI launches Nova model"),
            frozenset(tokenize("OpenAI launches Nova model")),
            NOW,
        ),
        settings,
    )
    titles = [candidate.item.title for candidate in found.candidates]

    assert "Rust 1.90 is out" not in titles
    assert set(titles) == {"OpenAI releases Nova", "Nova AI model released by OpenAI"}
    assert found.candidates == sorted(found.candidates, key=lambda c: -c.score)
    assert not found.truncated


async def test_candidate_limit_prefers_relevance_before_recency(
    service: IngestionService, session: AsyncSession, source: Source, settings: Settings
) -> None:
    await service.store(
        [
            make_raw_item(
                source,
                external_id="relevant",
                title="Kubernetes 1.37 adds in-place pod resizing",
                published_at=NOW - timedelta(hours=12),
            ),
            make_raw_item(
                source,
                external_id="recent-weak",
                title="Kubernetes community update",
                published_at=NOW,
            ),
        ]
    )
    await service.normalize_pending(limit=10)
    tight = settings.model_copy(update={"dedup_max_candidates": 1})

    found = await find_candidates(
        session,
        Signature(
            fingerprint("Kubernetes 1.37 in-place pod resizing"),
            frozenset(tokenize("Kubernetes 1.37 in-place pod resizing")),
            NOW,
        ),
        tight,
    )

    assert [candidate.item.title for candidate in found.candidates] == [
        "Kubernetes 1.37 adds in-place pod resizing"
    ]
    assert found.truncated


async def test_candidates_outside_the_window_are_not_returned(
    service: IngestionService, session: AsyncSession, source: Source, settings: Settings
) -> None:
    await service.store(
        [
            make_raw_item(
                source,
                external_id="ancient",
                title="OpenAI releases Nova",
                published_at=NOW - timedelta(days=90),
            )
        ]
    )
    await service.normalize_pending(limit=10)

    found = await find_candidates(
        session,
        Signature(
            fingerprint("OpenAI releases Nova"),
            frozenset(tokenize("OpenAI releases Nova")),
            NOW,
        ),
        settings,
    )

    assert found.candidates == []


async def test_a_clipped_neighbourhood_says_so(
    service: IngestionService, session: AsyncSession, source: Source, settings: Settings
) -> None:
    """Truncation is by recency and ranking is by similarity; the two are
    unrelated, so a silent cut could drop the real match."""
    await _store_normalized(
        service,
        session,
        source,
        {str(index): f"Kubernetes note number {index}" for index in range(6)},
    )
    tight = settings.model_copy(update={"dedup_max_candidates": 3})

    found = await find_candidates(
        session,
        Signature(fingerprint("Kubernetes note"), frozenset(tokenize("Kubernetes note")), NOW),
        tight,
    )

    assert len(found.candidates) == 3
    assert found.truncated


async def test_an_item_can_exclude_itself_from_its_own_neighbourhood(
    service: IngestionService, session: AsyncSession, source: Source, settings: Settings
) -> None:
    await _store_normalized(service, session, source, {"a": "OpenAI releases Nova"})
    stored = (await session.execute(select(NormalizedItem))).scalar_one()

    found = await find_candidates(session, Signature.of(stored), settings, exclude_id=stored.id)

    assert found.candidates == []


async def test_above_the_threshold_filters_the_neighbourhood(
    service: IngestionService, session: AsyncSession, source: Source, settings: Settings
) -> None:
    await _store_normalized(
        service,
        session,
        source,
        {"a": "OpenAI releases Nova", "b": "Nova pricing changes for enterprise"},
    )

    found = await find_candidates(
        session,
        Signature(
            fingerprint("OpenAI launches Nova"),
            frozenset(tokenize("OpenAI launches Nova")),
            NOW,
        ),
        settings,
    )

    assert len(found.candidates) == 2
    assert [c.item.title for c in found.above(settings.dedup_similarity_threshold)] == [
        "OpenAI releases Nova"
    ]
    best = found.best()
    assert best is not None and best.item.title == "OpenAI releases Nova"


async def test_a_second_normalizer_yields_instead_of_racing(
    service: IngestionService,
    session: AsyncSession,
    source: Source,
    database: Database,
) -> None:
    """The lock is what stops two workers creating a row for one publication.

    ``FOR UPDATE SKIP LOCKED`` protects the raw rows, not the deduplication
    lookup: the other worker's insert stays invisible until it commits, so
    both would pass their own "is this already here?" check.
    """
    await service.store([make_raw_item(source, external_id="1")])

    # A genuinely separate connection, standing in for the other worker.
    async with database.session() as other_worker:
        held = await other_worker.execute(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": NORMALIZATION_LOCK_KEY}
        )
        assert held.scalar_one() is True

        report = await service.normalize_pending(limit=10)

    assert report == NormalizationReport()
    assert await count(session, NormalizedItem) == 0

    # ...and once the other worker is gone, the batch is picked up normally.
    assert (await service.normalize_pending(limit=10)).created == 1
