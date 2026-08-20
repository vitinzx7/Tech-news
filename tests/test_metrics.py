"""Bounded operational metrics and their read-only endpoint."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import FastAPI
from httpx import AsyncClient

from app.domain.enums import StoryStatus
from app.services.clustering import ClusteringReport
from app.services.ingestion import IngestionReport, NormalizationReport
from app.services.metrics import MetricsRegistry
from app.services.pipeline import PipelineReport, SourceRunReport
from app.services.trends import StatusTransition, TrendReport

AT = datetime(2026, 8, 20, 15, 0, tzinfo=UTC)


def _report(*runs: SourceRunReport) -> PipelineReport:
    transition = StatusTransition(
        uuid.UUID("00000000-0000-0000-0000-000000000001"),
        StoryStatus.NEW,
        StoryStatus.RISING,
    )
    return PipelineReport(
        started_at=AT,
        source_runs=list(runs),
        ingestion=IngestionReport(received=10, stored=7, already_known=3),
        normalization=NormalizationReport(processed=7, created=5, unusable=1, repeats=1),
        clustering=ClusteringReport(
            processed=5,
            assigned=5,
            stories_created=4,
            stories_updated=1,
            topic_links_touched=2,
        ),
        trends=TrendReport(
            considered=4,
            scored=4,
            snapshots_created=4,
            transitions=[transition],
        ),
        processed_stages=True,
        stage_durations_seconds={
            "collection": 0.4,
            "normalization": 0.3,
            "clustering": 0.5,
            "trends": 0.2,
        },
        duration_seconds=1.5,
    )


def test_registry_accumulates_pipeline_source_and_stage_metrics() -> None:
    registry = MetricsRegistry(max_sources=10)
    report = _report(
        SourceRunReport(
            "hackernews",
            "hackernews",
            True,
            collected=10,
            stored=7,
            already_known=3,
            duration_seconds=0.4,
        ),
        SourceRunReport(
            "rss-broken",
            "rss",
            False,
            duration_seconds=0.2,
            error_type="TimeoutError",
        ),
    )

    registry.record_pipeline(report, finished_at=AT)
    snapshot = registry.snapshot()

    assert snapshot["cycles"] == {
        "total": 1,
        "with_errors_total": 1,
        "last_at": AT,
        "last_duration_seconds": 1.5,
        "last_error_type": "TimeoutError",
    }
    assert snapshot["totals"]["items_ignored_total"] == 5
    assert snapshot["totals"]["stories_created_total"] == 4
    assert snapshot["totals"]["trend_transitions_total"] == 1
    assert snapshot["collectors"][0]["source"] == "hackernews"
    assert snapshot["collectors"][1]["last_failure_type"] == "TimeoutError"
    stages = {stage["name"]: stage for stage in snapshot["stages"]}
    assert stages["normalization"]["last_duration_seconds"] == 0.3
    assert stages["normalization"]["failures_total"] == 0


def test_stage_errors_and_uncaught_cycle_failures_are_counted() -> None:
    registry = MetricsRegistry(max_sources=2)
    report = _report()
    report.stage_errors = ["normalization"]
    report.stage_error_types = {"normalization": "DataError"}

    registry.record_pipeline(report, finished_at=AT)
    registry.record_cycle_failure("OperationalError", duration_seconds=0.25, failed_at=AT)
    snapshot = registry.snapshot()
    stages = {stage["name"]: stage for stage in snapshot["stages"]}

    assert snapshot["cycles"]["total"] == 2
    assert snapshot["cycles"]["with_errors_total"] == 2
    assert snapshot["cycles"]["last_error_type"] == "OperationalError"
    assert stages["normalization"]["failures_total"] == 1
    assert stages["collection"]["failures_total"] == 1


def test_source_metric_cardinality_is_bounded_without_losing_totals() -> None:
    registry = MetricsRegistry(max_sources=1)
    report = _report(
        SourceRunReport("one", "rss", True, collected=5, stored=5),
        SourceRunReport("two", "rss", True, collected=5, stored=2, already_known=3),
    )

    registry.record_pipeline(report, finished_at=AT)
    snapshot = registry.snapshot()

    assert len(snapshot["collectors"]) == 1
    assert snapshot["source_metric_updates_dropped_total"] == 1
    assert snapshot["totals"]["raw_received_total"] == 10


async def test_metrics_endpoint_starts_empty_and_is_not_cached(
    app: FastAPI, client: AsyncClient
) -> None:
    response = await client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["cycles"]["total"] == 0
    assert payload["collectors"] == []
    assert {stage["name"] for stage in payload["stages"]} == {
        "collection",
        "normalization",
        "clustering",
        "trends",
    }
    assert app.state.metrics.snapshot()["cycles"]["total"] == 0
