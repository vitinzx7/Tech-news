"""Public shape of the bounded process-local operational metrics."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class CycleMetrics(BaseModel):
    total: int = Field(ge=0)
    with_errors_total: int = Field(ge=0)
    last_at: datetime | None
    last_duration_seconds: float | None = Field(default=None, ge=0)
    last_error_type: str | None


class PipelineTotals(BaseModel):
    raw_received_total: int = Field(ge=0)
    raw_stored_total: int = Field(ge=0)
    raw_already_known_total: int = Field(ge=0)
    normalization_processed_total: int = Field(ge=0)
    normalized_created_total: int = Field(ge=0)
    normalization_unusable_total: int = Field(ge=0)
    normalization_repeats_total: int = Field(ge=0)
    items_ignored_total: int = Field(ge=0)
    stories_created_total: int = Field(ge=0)
    stories_updated_total: int = Field(ge=0)
    topic_links_touched_total: int = Field(ge=0)
    stories_scored_total: int = Field(ge=0)
    trend_snapshots_created_total: int = Field(ge=0)
    trend_transitions_total: int = Field(ge=0)


class StageMetrics(BaseModel):
    name: str
    runs_total: int = Field(ge=0)
    failures_total: int = Field(ge=0)
    duration_seconds_total: float = Field(ge=0)
    last_duration_seconds: float | None = Field(default=None, ge=0)
    last_run_at: datetime | None
    last_failure_at: datetime | None
    last_failure_type: str | None


class CollectorMetrics(BaseModel):
    source: str
    collector: str
    runs_total: int = Field(ge=0)
    failures_total: int = Field(ge=0)
    collected_total: int = Field(ge=0)
    stored_total: int = Field(ge=0)
    already_known_total: int = Field(ge=0)
    duration_seconds_total: float = Field(ge=0)
    last_duration_seconds: float | None = Field(default=None, ge=0)
    last_run_at: datetime | None
    last_success_at: datetime | None
    last_failure_at: datetime | None
    last_failure_type: str | None


class MetricsResponse(BaseModel):
    process_started_at: datetime
    cycles: CycleMetrics
    totals: PipelineTotals
    stages: list[StageMetrics]
    collectors: list[CollectorMetrics]
    source_metric_capacity: int = Field(ge=1)
    source_metric_updates_dropped_total: int = Field(ge=0)
