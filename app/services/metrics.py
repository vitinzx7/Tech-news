"""Bounded, process-local operational metrics for the MVP."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.services.pipeline import PipelineReport, SourceRunReport


@dataclass(slots=True)
class StageMetric:
    name: str
    runs_total: int = 0
    failures_total: int = 0
    duration_seconds_total: float = 0.0
    last_duration_seconds: float | None = None
    last_run_at: datetime | None = None
    last_failure_at: datetime | None = None
    last_failure_type: str | None = None


@dataclass(slots=True)
class CollectorMetric:
    source: str
    collector: str
    runs_total: int = 0
    failures_total: int = 0
    collected_total: int = 0
    stored_total: int = 0
    already_known_total: int = 0
    duration_seconds_total: float = 0.0
    last_duration_seconds: float | None = None
    last_run_at: datetime | None = None
    last_success_at: datetime | None = None
    last_failure_at: datetime | None = None
    last_failure_type: str | None = None


_TOTAL_NAMES = (
    "raw_received_total",
    "raw_stored_total",
    "raw_already_known_total",
    "normalization_processed_total",
    "normalized_created_total",
    "normalization_unusable_total",
    "normalization_repeats_total",
    "items_ignored_total",
    "stories_created_total",
    "stories_updated_total",
    "topic_links_touched_total",
    "stories_scored_total",
    "trend_snapshots_created_total",
    "trend_transitions_total",
)


class MetricsRegistry:
    """Accumulate low-cardinality counters without an external backend.

    Updates and snapshots contain no ``await`` and run on the application's
    event-loop thread, so a lock would add ceremony without protecting a real
    concurrent access path. The per-source map has a fixed ceiling; aggregate
    counters continue after that ceiling is reached.
    """

    def __init__(self, *, max_sources: int) -> None:
        if max_sources < 1:
            raise ValueError("metrics source capacity must be positive")
        self.started_at = datetime.now(tz=UTC)
        self._max_sources = max_sources
        self._collectors: dict[str, CollectorMetric] = {}
        self._stages = {
            name: StageMetric(name)
            for name in ("collection", "normalization", "clustering", "trends")
        }
        self._totals: Counter[str] = Counter()
        self.cycles_total = 0
        self.cycles_with_errors_total = 0
        self.source_metric_updates_dropped_total = 0
        self.last_cycle_at: datetime | None = None
        self.last_cycle_duration_seconds: float | None = None
        self.last_cycle_error_type: str | None = None

    def record_pipeline(
        self, report: PipelineReport, *, finished_at: datetime | None = None
    ) -> None:
        finished_at = finished_at or datetime.now(tz=UTC)
        self.cycles_total += 1
        self.last_cycle_at = finished_at
        self.last_cycle_duration_seconds = report.duration_seconds

        source_errors = [run.error_type for run in report.source_runs if not run.succeeded]
        stage_errors = list(report.stage_error_types.values())
        errors = [error for error in source_errors + stage_errors if error is not None]
        has_errors = any(not run.succeeded for run in report.source_runs) or bool(
            report.stage_errors
        )
        self.last_cycle_error_type = (
            (",".join(dict.fromkeys(errors)) or "UnknownError") if has_errors else None
        )
        if has_errors:
            self.cycles_with_errors_total += 1

        for run in report.source_runs:
            self._record_source(run, finished_at)
        for name, duration in report.stage_durations_seconds.items():
            self._record_stage(
                name,
                duration,
                finished_at,
                report.stage_error_types.get(name),
            )

        ignored = (
            report.ingestion.already_known
            + report.normalization.unusable
            + report.normalization.repeats
        )
        self._totals.update(
            {
                "raw_received_total": report.ingestion.received,
                "raw_stored_total": report.ingestion.stored,
                "raw_already_known_total": report.ingestion.already_known,
                "normalization_processed_total": report.normalization.processed,
                "normalized_created_total": report.normalization.created,
                "normalization_unusable_total": report.normalization.unusable,
                "normalization_repeats_total": report.normalization.repeats,
                "items_ignored_total": ignored,
                "stories_created_total": report.clustering.stories_created,
                "stories_updated_total": report.clustering.stories_updated,
                "topic_links_touched_total": report.clustering.topic_links_touched,
                "stories_scored_total": report.trends.scored,
                "trend_snapshots_created_total": report.trends.snapshots_created,
                "trend_transitions_total": len(report.trends.transitions),
            }
        )

    def record_cycle_failure(
        self,
        error_type: str,
        *,
        duration_seconds: float,
        failed_at: datetime | None = None,
    ) -> None:
        failed_at = failed_at or datetime.now(tz=UTC)
        self.cycles_total += 1
        self.cycles_with_errors_total += 1
        self.last_cycle_at = failed_at
        self.last_cycle_duration_seconds = duration_seconds
        self.last_cycle_error_type = error_type
        self._record_stage("collection", duration_seconds, failed_at, error_type)

    def snapshot(self) -> dict[str, Any]:
        return {
            "process_started_at": self.started_at,
            "cycles": {
                "total": self.cycles_total,
                "with_errors_total": self.cycles_with_errors_total,
                "last_at": self.last_cycle_at,
                "last_duration_seconds": self.last_cycle_duration_seconds,
                "last_error_type": self.last_cycle_error_type,
            },
            "totals": {name: self._totals[name] for name in _TOTAL_NAMES},
            "stages": [self._stage_snapshot(self._stages[name]) for name in sorted(self._stages)],
            "collectors": [
                self._collector_snapshot(self._collectors[source])
                for source in sorted(self._collectors)
            ],
            "source_metric_capacity": self._max_sources,
            "source_metric_updates_dropped_total": (self.source_metric_updates_dropped_total),
        }

    def _record_source(self, run: SourceRunReport, at: datetime) -> None:
        metric = self._collectors.get(run.source_slug)
        if metric is None:
            if len(self._collectors) >= self._max_sources:
                self.source_metric_updates_dropped_total += 1
                return
            metric = CollectorMetric(run.source_slug, run.collector_name)
            self._collectors[run.source_slug] = metric

        metric.collector = run.collector_name
        metric.runs_total += 1
        metric.collected_total += run.collected
        metric.stored_total += run.stored
        metric.already_known_total += run.already_known
        metric.duration_seconds_total += run.duration_seconds
        metric.last_duration_seconds = run.duration_seconds
        metric.last_run_at = at
        if run.succeeded:
            metric.last_success_at = at
        else:
            metric.failures_total += 1
            metric.last_failure_at = at
            metric.last_failure_type = run.error_type

    def _record_stage(
        self,
        name: str,
        duration: float,
        at: datetime,
        error_type: str | None,
    ) -> None:
        metric = self._stages.get(name)
        if metric is None:
            return
        metric.runs_total += 1
        metric.duration_seconds_total += duration
        metric.last_duration_seconds = duration
        metric.last_run_at = at
        if error_type is not None:
            metric.failures_total += 1
            metric.last_failure_at = at
            metric.last_failure_type = error_type

    @staticmethod
    def _stage_snapshot(metric: StageMetric) -> dict[str, Any]:
        return {
            "name": metric.name,
            "runs_total": metric.runs_total,
            "failures_total": metric.failures_total,
            "duration_seconds_total": metric.duration_seconds_total,
            "last_duration_seconds": metric.last_duration_seconds,
            "last_run_at": metric.last_run_at,
            "last_failure_at": metric.last_failure_at,
            "last_failure_type": metric.last_failure_type,
        }

    @staticmethod
    def _collector_snapshot(metric: CollectorMetric) -> dict[str, Any]:
        return {
            "source": metric.source,
            "collector": metric.collector,
            "runs_total": metric.runs_total,
            "failures_total": metric.failures_total,
            "collected_total": metric.collected_total,
            "stored_total": metric.stored_total,
            "already_known_total": metric.already_known_total,
            "duration_seconds_total": metric.duration_seconds_total,
            "last_duration_seconds": metric.last_duration_seconds,
            "last_run_at": metric.last_run_at,
            "last_success_at": metric.last_success_at,
            "last_failure_at": metric.last_failure_at,
            "last_failure_type": metric.last_failure_type,
        }
