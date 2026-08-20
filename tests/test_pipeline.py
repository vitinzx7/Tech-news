"""Continuous pipeline scheduling, isolation and application ownership."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update

import app.main as main_module
import app.services.pipeline as pipeline_module
from app.collectors import Collector
from app.core.config import Settings
from app.core.events import EventBroker
from app.core.http import RateLimitedError, SafeHttpClient
from app.database.session import Database
from app.domain.models import NormalizedItem, RawItem, Source, Story
from app.repositories import SourceRepository
from app.services.metrics import MetricsRegistry
from app.services.pipeline import ContinuousPipeline, PipelineReport
from app.services.scheduler import PipelineScheduler
from tests.factories import NOW, make_raw_item, make_source


class StubCollector(Collector):
    name = "stub"

    def __init__(
        self,
        source: Source,
        client: SafeHttpClient,
        settings: Settings,
        *,
        items: list[RawItem],
        calls: list[str],
        error: Exception | None = None,
    ) -> None:
        super().__init__(source, client, settings)
        self._items = items
        self._calls = calls
        self._error = error

    async def collect(self) -> list[RawItem]:
        self._calls.append(self.source.slug)
        if self._error is not None:
            raise self._error
        return self._items


def _slug(label: str) -> str:
    # Seeded sources also start with NULL last_polled_at. This prefix makes the
    # test rows the first claims without mutating the production catalogue.
    return f"000-{label}-{uuid.uuid4().hex[:10]}"


async def _persist_sources(database: Database, sources: list[Source]) -> None:
    async with database.session() as session:
        session.add_all(sources)
        await session.commit()


async def _cleanup_sources(database: Database, sources: list[Source]) -> None:
    source_ids = [source.id for source in sources]
    async with database.session() as session:
        story_rows = await session.execute(
            select(NormalizedItem.story_id).where(
                NormalizedItem.source_id.in_(source_ids),
                NormalizedItem.story_id.is_not(None),
            )
        )
        story_ids = {story_id for story_id in story_rows.scalars() if story_id is not None}
        if story_ids:
            await session.execute(delete(Story).where(Story.id.in_(story_ids)))
        await session.execute(delete(Source).where(Source.id.in_(source_ids)))
        await session.commit()


def _collector_factory(
    items: dict[str, list[RawItem]],
    calls: list[str],
    errors: dict[str, Exception] | None = None,
) -> Callable[[Source, SafeHttpClient, Settings], Collector]:
    errors = errors or {}

    def build(source: Source, client: SafeHttpClient, settings: Settings) -> Collector:
        return StubCollector(
            source,
            client,
            settings,
            items=items.get(source.slug, []),
            calls=calls,
            error=errors.get(source.slug),
        )

    return build


@pytest.mark.db
async def test_due_source_claims_are_disjoint_between_workers(
    database: Database, migrated_schema: None
) -> None:
    del migrated_schema
    sources = [make_source(_slug("claim-a")), make_source(_slug("claim-b"))]
    await _persist_sources(database, sources)
    try:
        async with database.session() as first, database.session() as second:
            first_claim = await SourceRepository(first).claim_due(now=NOW, limit=1)
            second_claim = await SourceRepository(second).claim_due(now=NOW, limit=1)

            assert {source.id for source in first_claim}.isdisjoint(
                source.id for source in second_claim
            )
            assert len(first_claim) == len(second_claim) == 1
            await first.rollback()
            await second.rollback()
    finally:
        await _cleanup_sources(database, sources)


@pytest.mark.db
async def test_pipeline_connects_collection_to_committed_story_and_events(
    database: Database,
    migrated_schema: None,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del migrated_schema
    sources = [make_source(_slug("flow-a")), make_source(_slug("flow-b"))]
    await _persist_sources(database, sources)
    calls: list[str] = []
    items = {
        sources[0].slug: [
            make_raw_item(
                sources[0],
                "flow-a",
                title="Python 3.14 released",
                url="https://example.test/a/python-314",
                published_at=NOW,
            )
        ],
        sources[1].slug: [
            make_raw_item(
                sources[1],
                "flow-b",
                title="Python 3.14 is now available",
                url="https://example.test/b/python-314",
                published_at=NOW + timedelta(minutes=5),
            )
        ],
    }
    monkeypatch.setattr(
        pipeline_module, "build_collector", _collector_factory(items, calls)
    )
    bounded = settings.model_copy(
        update={
            "scheduler_claim_limit": 2,
            "scheduler_source_concurrency": 2,
            "pipeline_max_batches_per_cycle": 2,
        }
    )
    broker = EventBroker(max_subscribers=2, queue_size=10)
    subscription = broker.subscribe()
    client = SafeHttpClient(bounded)
    try:
        pipeline = ContinuousPipeline(database, client, bounded, broker)
        report = await pipeline.run_cycle(now=NOW)

        assert report.sources_claimed == 2
        assert report.ingestion.stored == 2
        assert report.normalization.created == 2
        assert (report.clustering.stories_created, report.clustering.stories_updated) == (1, 1)
        assert report.stage_errors == []
        assert set(report.stage_durations_seconds) == {
            "collection",
            "normalization",
            "clustering",
            "trends",
        }
        assert report.duration_seconds > 0
        first_event = subscription.queue.get_nowait()
        assert first_event.type == "story.created"
        assert first_event.story_id == report.clustering.created_story_ids[0]

        async with database.session() as session:
            story_count = await session.scalar(
                select(func.count(Story.id)).where(
                    Story.id == report.clustering.created_story_ids[0]
                )
            )
            item_count = await session.scalar(
                select(func.count(NormalizedItem.id)).where(
                    NormalizedItem.source_id.in_([source.id for source in sources])
                )
            )
        assert (story_count, item_count) == (1, 2)
        assert set(calls) == {source.slug for source in sources}

        items[sources[0].slug] = [
            make_raw_item(
                sources[0],
                "flow-a-followup",
                title="Python 3.14 launch announced",
                url="https://example.test/a/python-314-followup",
                published_at=NOW + timedelta(minutes=10),
            )
        ]
        items[sources[1].slug] = []
        # Keep this assertion about event publication isolated from the seeded
        # catalogue, whose never-polled rows correctly take scheduling priority.
        async with database.session() as session:
            await session.execute(
                update(Source)
                .where(Source.id.in_([source.id for source in sources]))
                .values(last_polled_at=None)
            )
            await session.commit()
        followup = await pipeline.run_cycle(now=NOW + timedelta(seconds=300))
        later_events = []
        while not subscription.queue.empty():
            later_events.append(subscription.queue.get_nowait())

        assert followup.ingestion.stored == 1
        assert (followup.clustering.stories_created, followup.clustering.stories_updated) == (
            0,
            1,
        )
        assert any(event.type == "story.updated" for event in later_events)
    finally:
        subscription.close()
        await client.aclose()
        await _cleanup_sources(database, sources)


@pytest.mark.db
async def test_failed_source_is_isolated_and_not_retried_before_its_interval(
    database: Database,
    migrated_schema: None,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    del migrated_schema
    failed = make_source(_slug("failed"), poll_interval_seconds=300)
    working = make_source(_slug("working"), poll_interval_seconds=300)
    sources = [failed, working]
    await _persist_sources(database, sources)
    calls: list[str] = []
    items = {
        working.slug: [
            make_raw_item(
                working,
                "working",
                title="Rust 1.90 released",
                published_at=NOW,
            )
        ]
    }
    monkeypatch.setattr(
        pipeline_module,
        "build_collector",
        _collector_factory(
            items,
            calls,
            errors={failed.slug: RuntimeError("remote-secret-must-not-be-logged")},
        ),
    )
    bounded = settings.model_copy(
        update={"scheduler_claim_limit": 2, "scheduler_source_concurrency": 2}
    )
    broker = EventBroker(max_subscribers=1, queue_size=5)
    client = SafeHttpClient(bounded)
    caplog.set_level(logging.ERROR)
    pipeline = ContinuousPipeline(database, client, bounded, broker)
    try:
        first = await pipeline.run_cycle(now=NOW)
        async with database.session() as session:
            claimed_before_interval = await SourceRepository(session).claim_due(
                now=NOW + timedelta(seconds=299), limit=100
            )
            claimed_ids = {source.id for source in claimed_before_interval}
            await session.rollback()
        async with database.session() as session:
            claimed_at_interval = await SourceRepository(session).claim_due(
                now=NOW + timedelta(seconds=300), limit=100
            )
            claimed_at_interval_ids = {source.id for source in claimed_at_interval}
            await session.rollback()

        by_slug = {run.source_slug: run for run in first.source_runs}
        assert by_slug[failed.slug].succeeded is False
        assert by_slug[failed.slug].error_type == "RuntimeError"
        assert by_slug[working.slug].succeeded is True
        assert by_slug[working.slug].stored == 1
        assert failed.id not in claimed_ids
        assert working.id not in claimed_ids
        assert {failed.id, working.id} <= claimed_at_interval_ids
        assert calls.count(failed.slug) == 1
        assert "remote-secret-must-not-be-logged" not in caplog.text
    finally:
        await client.aclose()
        await _cleanup_sources(database, sources)


@pytest.mark.db
async def test_rate_limited_source_persists_its_retry_window(
    database: Database,
    migrated_schema: None,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del migrated_schema
    source = make_source(_slug("rate-limited"), poll_interval_seconds=30)
    await _persist_sources(database, [source])
    calls: list[str] = []
    monkeypatch.setattr(
        pipeline_module,
        "build_collector",
        _collector_factory(
            {}, calls, errors={source.slug: RateLimitedError("quota", retry_after=120)}
        ),
    )
    bounded = settings.model_copy(update={"scheduler_claim_limit": 1})
    broker = EventBroker(max_subscribers=1, queue_size=5)
    client = SafeHttpClient(bounded)
    observed_before = datetime.now(tz=UTC)
    try:
        report = await ContinuousPipeline(database, client, bounded, broker).run_cycle()
        async with database.session() as session:
            last_polled_at = await session.scalar(
                select(Source.last_polled_at).where(Source.id == source.id)
            )

        assert report.source_runs[0].retry_after_seconds == 120
        assert calls == [source.slug]
        assert last_polled_at is not None
        assert last_polled_at + timedelta(seconds=30) >= observed_before + timedelta(
            seconds=120
        )
    finally:
        await client.aclose()
        await _cleanup_sources(database, [source])


class RecordingRunner:
    def __init__(self, *, block: bool = False) -> None:
        self.calls = 0
        self.entered = asyncio.Event()
        self.cancelled = asyncio.Event()
        self._block = block

    async def run_cycle(self) -> PipelineReport:
        self.calls += 1
        self.entered.set()
        try:
            if self._block:
                await asyncio.Event().wait()
        finally:
            if self._block:
                self.cancelled.set()
        return PipelineReport(started_at=datetime.now(tz=UTC))


async def test_scheduler_stops_without_starting_another_cycle(settings: Settings) -> None:
    runner = RecordingRunner()
    metrics = MetricsRegistry(max_sources=2)
    scheduler = PipelineScheduler(runner, settings, metrics)

    scheduler.start()
    await asyncio.wait_for(runner.entered.wait(), timeout=1)
    await scheduler.stop()

    assert scheduler.running is False
    assert runner.calls == 1
    assert metrics.snapshot()["cycles"]["total"] == 1


async def test_scheduler_cancels_a_stuck_cycle_after_shutdown_budget(
    settings: Settings,
) -> None:
    runner = RecordingRunner(block=True)
    short = settings.model_copy(update={"scheduler_shutdown_timeout_seconds": 0.01})
    scheduler = PipelineScheduler(runner, short)

    scheduler.start()
    await asyncio.wait_for(runner.entered.wait(), timeout=1)
    await scheduler.stop()

    assert runner.cancelled.is_set()
    assert scheduler.running is False


async def test_scheduler_records_an_uncaught_cycle_failure(settings: Settings) -> None:
    entered = asyncio.Event()

    class FailingRunner:
        async def run_cycle(self) -> PipelineReport:
            entered.set()
            raise RuntimeError("must not leave the scheduler")

    metrics = MetricsRegistry(max_sources=2)
    scheduler = PipelineScheduler(FailingRunner(), settings, metrics)

    scheduler.start()
    await asyncio.wait_for(entered.wait(), timeout=1)
    await scheduler.stop()

    cycles = metrics.snapshot()["cycles"]
    assert cycles["total"] == 1
    assert cycles["with_errors_total"] == 1
    assert cycles["last_error_type"] == "RuntimeError"


async def test_lifespan_owns_scheduler_and_outbound_client(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    class FakeDatabase:
        def __init__(self, _settings: Settings) -> None:
            events.append("database.created")

        async def dispose(self) -> None:
            events.append("database.closed")

    class FakeClient:
        def __init__(self, _settings: Settings) -> None:
            events.append("client.created")

        async def aclose(self) -> None:
            events.append("client.closed")

    class FakePipeline:
        def __init__(self, *_args: Any) -> None:
            events.append("pipeline.created")

    class FakeScheduler:
        def __init__(self, _pipeline: Any, _settings: Settings, _metrics: Any) -> None:
            events.append("scheduler.created")

        def start(self) -> None:
            events.append("scheduler.started")

        async def stop(self) -> None:
            events.append("scheduler.stopped")

    monkeypatch.setattr(main_module, "Database", FakeDatabase)
    monkeypatch.setattr(main_module, "SafeHttpClient", FakeClient)
    monkeypatch.setattr(main_module, "ContinuousPipeline", FakePipeline)
    monkeypatch.setattr(main_module, "PipelineScheduler", FakeScheduler)
    app = main_module.create_app(settings.model_copy(update={"scheduler_enabled": True}))

    async with app.router.lifespan_context(app):
        assert app.state.scheduler is not None

    assert events == [
        "database.created",
        "client.created",
        "pipeline.created",
        "scheduler.created",
        "scheduler.started",
        "scheduler.stopped",
        "client.closed",
        "database.closed",
    ]
