"""One bounded pass through the complete collection and ranking pipeline."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from app.collectors import UnknownCollectorError, build_collector, run_collector
from app.core.config import Settings
from app.core.events import EventBroker, EventType
from app.core.http import MAX_RETRY_AFTER, SafeHttpClient
from app.database.session import Database
from app.domain.enums import StoryStatus
from app.domain.models import Source
from app.repositories import SourceRepository
from app.services.clustering import ClusteringReport, StoryClusteringService
from app.services.ingestion import IngestionReport, IngestionService, NormalizationReport
from app.services.trends import TrendEngine, TrendReport

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SourceRunReport:
    source_slug: str
    succeeded: bool
    collected: int = 0
    stored: int = 0
    already_known: int = 0
    duration_seconds: float = 0.0
    error_type: str | None = None
    retry_after_seconds: float | None = None


@dataclass(slots=True)
class PipelineReport:
    started_at: datetime
    sources_claimed: int = 0
    source_runs: list[SourceRunReport] = field(default_factory=list)
    ingestion: IngestionReport = field(default_factory=IngestionReport)
    normalization: NormalizationReport = field(default_factory=NormalizationReport)
    clustering: ClusteringReport = field(default_factory=ClusteringReport)
    trends: TrendReport = field(default_factory=TrendReport)
    processed_stages: bool = False
    stage_errors: list[str] = field(default_factory=list)


class ContinuousPipeline:
    """Coordinate source leases, isolated collection and committed derivation."""

    def __init__(
        self,
        database: Database,
        client: SafeHttpClient,
        settings: Settings,
        events: EventBroker,
    ) -> None:
        self._database = database
        self._client = client
        self._settings = settings
        self._events = events
        self._next_processing_at: datetime | None = None

    async def run_cycle(self, *, now: datetime | None = None) -> PipelineReport:
        now = now or datetime.now(tz=UTC)
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("pipeline cycle time must be timezone-aware")

        sources = await self._claim_sources(now)
        source_runs = await self._poll_sources(sources)
        report = PipelineReport(
            started_at=now,
            sources_claimed=len(sources),
            source_runs=source_runs,
        )
        for run in source_runs:
            report.ingestion += IngestionReport(
                received=run.collected,
                stored=run.stored,
                already_known=run.already_known,
            )

        if not self._should_process(now, sources):
            return report

        report.processed_stages = True
        self._next_processing_at = now + timedelta(
            seconds=self._settings.pipeline_processing_interval_seconds
        )
        report.normalization, normalization_error = await self._normalize_batches()
        if normalization_error is not None:
            report.stage_errors.append("normalization")

        report.clustering, clustering_error = await self._cluster_batches()
        if clustering_error is not None:
            report.stage_errors.append("clustering")
        self._publish_story_events(report.clustering)

        report.trends, trend_error = await self._calculate_trends(now)
        if trend_error is not None:
            report.stage_errors.append("trends")
        self._publish_trend_events(report.trends)

        logger.info(
            "pipeline_cycle_finished",
            extra={
                "sources_claimed": report.sources_claimed,
                "sources_succeeded": sum(run.succeeded for run in source_runs),
                "raw_stored": report.ingestion.stored,
                "normalized_created": report.normalization.created,
                "stories_created": report.clustering.stories_created,
                "stories_updated": report.clustering.stories_updated,
                "stories_scored": report.trends.scored,
                "stage_errors": report.stage_errors,
            },
        )
        return report

    async def _claim_sources(self, now: datetime) -> list[Source]:
        async with self._database.session() as session:
            sources = await SourceRepository(session).claim_due(
                now=now,
                limit=self._settings.scheduler_claim_limit,
            )
            await session.commit()
        return sources

    async def _poll_sources(self, sources: list[Source]) -> list[SourceRunReport]:
        semaphore = asyncio.Semaphore(self._settings.scheduler_source_concurrency)

        async def bounded(source: Source) -> SourceRunReport:
            async with semaphore:
                try:
                    return await self._poll_source(source)
                except Exception as exc:  # noqa: BLE001 - source isolation boundary
                    logger.error(
                        "source_pipeline_crashed",
                        extra={"source": source.slug, "error_type": type(exc).__name__},
                    )
                    return SourceRunReport(
                        source_slug=source.slug,
                        succeeded=False,
                        error_type=type(exc).__name__,
                    )

        return list(await asyncio.gather(*(bounded(source) for source in sources)))

    async def _poll_source(self, source: Source) -> SourceRunReport:
        try:
            collector = build_collector(source, self._client, self._settings)
        except UnknownCollectorError:
            logger.error(
                "source_has_unknown_collector",
                extra={"source": source.slug, "collector": source.collector},
            )
            return SourceRunReport(
                source_slug=source.slug,
                succeeded=False,
                error_type="UnknownCollectorError",
            )

        collection = await run_collector(
            collector,
            deadline_seconds=self._settings.collector_deadline_seconds,
        )
        if not collection.succeeded:
            if collection.retry_after_seconds is not None:
                await self._defer_rate_limited_source(
                    source, collection.retry_after_seconds
                )
            return SourceRunReport(
                source_slug=source.slug,
                succeeded=False,
                duration_seconds=collection.duration_seconds,
                error_type=collection.error_type,
                retry_after_seconds=collection.retry_after_seconds,
            )

        try:
            async with self._database.session() as session:
                ingestion = await IngestionService(session, self._settings).store(
                    collection.items
                )
                await session.commit()
        except Exception as exc:  # noqa: BLE001 - isolate one source's persistence
            # Driver errors can include connection strings. Type is enough for
            # the operator-facing signal; the readiness probe carries health.
            logger.error(
                "collector_persistence_failed",
                extra={"source": source.slug, "error_type": type(exc).__name__},
            )
            return SourceRunReport(
                source_slug=source.slug,
                succeeded=False,
                collected=len(collection.items),
                duration_seconds=collection.duration_seconds,
                error_type=type(exc).__name__,
            )

        return SourceRunReport(
            source_slug=source.slug,
            succeeded=True,
            collected=ingestion.received,
            stored=ingestion.stored,
            already_known=ingestion.already_known,
            duration_seconds=collection.duration_seconds,
        )

    async def _defer_rate_limited_source(
        self, source: Source, retry_after_seconds: float
    ) -> None:
        retry_after_seconds = min(MAX_RETRY_AFTER, max(0.0, retry_after_seconds))
        observed_at = datetime.now(tz=UTC)
        # Eligibility is `last_polled_at + poll_interval`. Move the stored
        # timestamp just far enough that eligibility lands after Retry-After.
        deferred_last_poll = observed_at + timedelta(
            seconds=retry_after_seconds - source.poll_interval_seconds
        )
        async with self._database.session() as session:
            await SourceRepository(session).advance_last_polled_at(
                source.id, deferred_last_poll
            )
            await session.commit()

    def _should_process(self, now: datetime, sources: list[Source]) -> bool:
        return bool(sources) or self._next_processing_at is None or now >= self._next_processing_at

    async def _normalize_batches(self) -> tuple[NormalizationReport, str | None]:
        total = NormalizationReport()
        for _ in range(self._settings.pipeline_max_batches_per_cycle):
            try:
                async with self._database.session() as session:
                    batch = await IngestionService(
                        session, self._settings
                    ).normalize_pending(self._settings.normalization_batch_limit)
                    await session.commit()
            except Exception as exc:  # noqa: BLE001 - isolate pipeline stages
                self._log_stage_failure("normalization", exc)
                return total, type(exc).__name__
            total += batch
            if batch.processed < self._settings.normalization_batch_limit:
                break
        return total, None

    async def _cluster_batches(self) -> tuple[ClusteringReport, str | None]:
        total = ClusteringReport()
        for _ in range(self._settings.pipeline_max_batches_per_cycle):
            try:
                async with self._database.session() as session:
                    batch = await StoryClusteringService(
                        session, self._settings
                    ).cluster_pending(self._settings.clustering_batch_limit)
                    await session.commit()
            except Exception as exc:  # noqa: BLE001 - isolate pipeline stages
                self._log_stage_failure("clustering", exc)
                return total, type(exc).__name__
            total += batch
            if batch.processed < self._settings.clustering_batch_limit:
                break
        return total, None

    async def _calculate_trends(self, now: datetime) -> tuple[TrendReport, str | None]:
        try:
            async with self._database.session() as session:
                report = await TrendEngine(session, self._settings).calculate(now=now)
                await session.commit()
        except Exception as exc:  # noqa: BLE001 - isolate pipeline stages
            self._log_stage_failure("trends", exc)
            return TrendReport(), type(exc).__name__
        return report, None

    @staticmethod
    def _log_stage_failure(stage: str, error: Exception) -> None:
        logger.error(
            "pipeline_stage_failed",
            extra={"stage": stage, "error_type": type(error).__name__},
        )

    def _publish_story_events(self, report: ClusteringReport) -> None:
        created = set(report.created_story_ids)
        for story_id in report.created_story_ids:
            self._events.publish("story.created", story_id)
        for story_id in report.updated_story_ids:
            if story_id not in created:
                self._events.publish("story.updated", story_id)

    def _publish_trend_events(self, report: TrendReport) -> None:
        for transition in report.transitions:
            event_type: EventType
            if transition.current == StoryStatus.RISING:
                event_type = "trend.rising"
            elif transition.current == StoryStatus.TRENDING:
                event_type = "trend.trending"
            elif transition.current == StoryStatus.COOLING:
                event_type = "trend.cooling"
            else:
                continue
            self._events.publish(
                event_type,
                transition.story_id,
                {
                    "previous_status": transition.previous.value,
                    "status": transition.current.value,
                },
            )
