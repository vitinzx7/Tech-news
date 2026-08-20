"""Metric-based trend and rising scores with immutable historical samples."""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.domain.enums import StoryStatus
from app.domain.models import NormalizedItem, Source, Story, TrendSnapshot

logger = logging.getLogger(__name__)

TREND_LOCK_KEY = 0x7EC45166
TRENDING_THRESHOLD = 68.0
RISING_THRESHOLD = 55.0
COOLING_DROP = 8.0
NEW_STATUS_HOURS = 2.0


@dataclass(frozen=True, slots=True)
class SourceEvidence:
    sources_count: int
    source_kinds_count: int
    average_weight: float


@dataclass(frozen=True, slots=True)
class ScoreComponents:
    recency: float
    source_diversity: float
    source_count: float
    velocity: float
    engagement: float
    credibility: float
    source_growth: float


@dataclass(frozen=True, slots=True)
class ScoreResult:
    trend_score: float
    rising_score: float
    status: StoryStatus
    components: ScoreComponents


@dataclass(frozen=True, slots=True)
class StatusTransition:
    story_id: uuid.UUID
    previous: StoryStatus
    current: StoryStatus


@dataclass(slots=True)
class TrendReport:
    considered: int = 0
    scored: int = 0
    snapshots_created: int = 0
    skipped_current_bucket: int = 0
    truncated: bool = False
    transitions: list[StatusTransition] = field(default_factory=list)


def snapshot_bucket(now: datetime, interval_seconds: int) -> datetime:
    """Floor an aware instant to the interval used as snapshot identity."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("trend calculation time must be timezone-aware")
    timestamp = int(now.timestamp())
    return datetime.fromtimestamp(timestamp - timestamp % interval_seconds, tz=UTC)


def calculate_scores(
    story: Story,
    evidence: SourceEvidence,
    previous: TrendSnapshot | None,
    *,
    now: datetime,
    recency_half_life_hours: float,
) -> ScoreResult:
    """Calculate scores from stored metrics only; no I/O and no model calls."""
    age_hours = max(0.0, (now - story.last_activity_at).total_seconds() / 3600)
    raw_lifetime_hours = max(0.0, (now - story.first_seen_at).total_seconds() / 3600)
    lifetime_hours = max(1.0, raw_lifetime_hours)
    recency = math.exp(-math.log(2) * age_hours / recency_half_life_hours)

    sources_count = max(0, evidence.sources_count)
    source_kinds_count = max(0, evidence.source_kinds_count)
    source_count = min(1.0, math.log1p(sources_count) / math.log(6))
    source_diversity = min(1.0, source_kinds_count / 4)
    credibility = min(1.0, max(0.0, evidence.average_weight) / 2)
    engagement = min(1.0, math.log1p(max(0, story.engagement)) / math.log1p(5_000))

    if previous is None:
        elapsed_hours = lifetime_hours
        added_items = max(0, story.items_count)
        added_sources = sources_count
    else:
        elapsed_hours = max(1 / 60, (now - previous.calculated_at).total_seconds() / 3600)
        added_items = max(0, story.items_count - previous.items_count)
        added_sources = max(0, sources_count - previous.sources_count)

    items_per_hour = added_items / elapsed_hours
    sources_per_hour = added_sources / elapsed_hours
    velocity = 1 - math.exp(-items_per_hour / 2)
    source_growth = 1 - math.exp(-sources_per_hour)

    trend_score = 100 * (
        0.25 * recency
        + 0.22 * source_diversity
        + 0.14 * source_count
        + 0.17 * velocity
        + 0.12 * engagement
        + 0.10 * credibility
    )
    positive_delta = (
        0.0 if previous is None else min(1.0, max(0.0, trend_score - previous.score) / 30)
    )
    rising_score = 100 * (
        0.46 * velocity
        + 0.22 * source_growth
        + 0.17 * recency
        + 0.15 * positive_delta
    )

    rounded_trend = round(max(0.0, min(100.0, trend_score)), 2)
    rounded_rising = round(max(0.0, min(100.0, rising_score)), 2)
    status = _status(
        previous,
        rounded_trend,
        rounded_rising,
        sources_count,
        age_hours,
        raw_lifetime_hours,
        added_items,
    )
    return ScoreResult(
        rounded_trend,
        rounded_rising,
        status,
        ScoreComponents(
            recency=round(recency, 4),
            source_diversity=round(source_diversity, 4),
            source_count=round(source_count, 4),
            velocity=round(velocity, 4),
            engagement=round(engagement, 4),
            credibility=round(credibility, 4),
            source_growth=round(source_growth, 4),
        ),
    )


def _status(
    previous: TrendSnapshot | None,
    trend_score: float,
    rising_score: float,
    sources_count: int,
    age_hours: float,
    lifetime_hours: float,
    added_items: int,
) -> StoryStatus:
    if (
        previous is not None
        and age_hours >= NEW_STATUS_HOURS
        and (trend_score <= previous.score - COOLING_DROP or rising_score < 20)
    ):
        return StoryStatus.COOLING
    if trend_score >= TRENDING_THRESHOLD and sources_count >= 2:
        return StoryStatus.TRENDING
    if rising_score >= RISING_THRESHOLD and sources_count >= 2 and added_items > 0:
        return StoryStatus.RISING
    if previous is None and lifetime_hours < NEW_STATUS_HOURS:
        return StoryStatus.NEW
    return StoryStatus.STABLE


class TrendEngine:
    """Score active stories once per configured interval."""

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self._session = session
        self._settings = settings

    async def calculate(self, *, now: datetime | None = None) -> TrendReport:
        now = now or datetime.now(tz=UTC)
        bucket = snapshot_bucket(now, self._settings.trend_snapshot_interval_seconds)
        if not await self._acquire_lock():
            logger.debug("trend_calculation_already_running")
            return TrendReport()

        stories, truncated = await self._fetch_stories(now)
        report = TrendReport(considered=len(stories), truncated=truncated)
        if not stories:
            return report

        evidence = await self._source_evidence(stories)
        previous = await self._latest_snapshots(stories)
        for story in stories:
            story_evidence = evidence.get(story.id, SourceEvidence(0, 0, 1.0))
            latest = previous.get(story.id)
            if latest is not None and latest.calculated_at >= bucket:
                report.skipped_current_bucket += 1
                continue

            score = calculate_scores(
                story,
                story_evidence,
                latest,
                now=bucket,
                recency_half_life_hours=self._settings.trend_recency_half_life_hours,
            )
            old_status = story.status
            story.trend_score = score.trend_score
            story.rising_score = score.rising_score
            story.status = score.status
            self._session.add(
                TrendSnapshot(
                    story_id=story.id,
                    score=score.trend_score,
                    rising_score=score.rising_score,
                    sources_count=story_evidence.sources_count,
                    items_count=story.items_count,
                    engagement=story.engagement,
                    calculated_at=bucket,
                )
            )
            if old_status != score.status:
                report.transitions.append(StatusTransition(story.id, old_status, score.status))
            report.scored += 1
            report.snapshots_created += 1

        await self._session.flush()
        logger.info(
            "stories_scored",
            extra={
                "considered": report.considered,
                "scored": report.scored,
                "snapshots_created": report.snapshots_created,
                "skipped_current_bucket": report.skipped_current_bucket,
                "transitions": len(report.transitions),
                "truncated": report.truncated,
            },
        )
        return report

    async def _acquire_lock(self) -> bool:
        result = await self._session.execute(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": TREND_LOCK_KEY}
        )
        return bool(result.scalar_one())

    async def _fetch_stories(self, now: datetime) -> tuple[list[Story], bool]:
        cutoff = now - timedelta(hours=self._settings.trend_active_window_hours)
        row_limit = self._settings.trend_max_stories_per_run
        query = (
            select(Story)
            .where(or_(Story.last_activity_at >= cutoff, Story.status != StoryStatus.COOLING))
            .order_by(Story.last_activity_at.desc(), Story.id)
            .limit(row_limit + 1)
            .with_for_update(skip_locked=True)
        )
        rows = list((await self._session.execute(query)).scalars())
        return rows[:row_limit], len(rows) > row_limit

    async def _source_evidence(self, stories: list[Story]) -> dict[uuid.UUID, SourceEvidence]:
        story_ids = [story.id for story in stories]
        result = await self._session.execute(
            select(
                NormalizedItem.story_id,
                func.count(func.distinct(NormalizedItem.source_id)),
                func.count(func.distinct(Source.kind)),
                func.avg(Source.weight),
            )
            .join(Source, Source.id == NormalizedItem.source_id)
            .where(NormalizedItem.story_id.in_(story_ids))
            .group_by(NormalizedItem.story_id)
        )
        return {
            story_id: SourceEvidence(int(source_count), int(kind_count), float(average_weight))
            for story_id, source_count, kind_count, average_weight in result
            if story_id is not None
        }

    async def _latest_snapshots(self, stories: list[Story]) -> dict[uuid.UUID, TrendSnapshot]:
        query = (
            select(TrendSnapshot)
            .where(TrendSnapshot.story_id.in_([story.id for story in stories]))
            .order_by(TrendSnapshot.story_id, TrendSnapshot.calculated_at.desc())
            .distinct(TrendSnapshot.story_id)
        )
        snapshots = (await self._session.execute(query)).scalars()
        return {snapshot.story_id: snapshot for snapshot in snapshots}
