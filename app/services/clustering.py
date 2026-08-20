"""Incrementally group normalized items into bounded, explainable stories."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.domain.models import NormalizedItem, Story, StoryTopic, Topic
from app.services.deduplication import Signature, similarity
from app.services.tokenization import fingerprint, weighted_size
from app.services.topics import TopicMatch, classify_topics

logger = logging.getLogger(__name__)

CLUSTERING_LOCK_KEY = 0x7EC45165


@dataclass(slots=True)
class ClusteringReport:
    processed: int = 0
    assigned: int = 0
    stories_created: int = 0
    stories_updated: int = 0
    topic_links_touched: int = 0
    candidate_sets_truncated: int = 0
    created_story_ids: list[uuid.UUID] = field(default_factory=list)
    updated_story_ids: list[uuid.UUID] = field(default_factory=list)

    def __add__(self, other: ClusteringReport) -> ClusteringReport:
        return ClusteringReport(
            processed=self.processed + other.processed,
            assigned=self.assigned + other.assigned,
            stories_created=self.stories_created + other.stories_created,
            stories_updated=self.stories_updated + other.stories_updated,
            topic_links_touched=self.topic_links_touched + other.topic_links_touched,
            candidate_sets_truncated=(
                self.candidate_sets_truncated + other.candidate_sets_truncated
            ),
            created_story_ids=_unique_ids(
                self.created_story_ids + other.created_story_ids
            ),
            updated_story_ids=_unique_ids(
                self.updated_story_ids + other.updated_story_ids
            ),
        )


@dataclass(frozen=True, slots=True)
class StoryCandidate:
    story: Story
    source_ids: frozenset[uuid.UUID]
    score: float


def item_engagement(item: NormalizedItem) -> int:
    """Aggregate the four normalized counters while preserving missing values."""
    return sum(value for value in (item.likes, item.comments, item.shares, item.score) if value)


def representative_title(
    current_title: str,
    current_tokens: list[str],
    new_title: str,
    new_tokens: list[str],
) -> tuple[str, list[str]]:
    """Choose a representative title with an order-independent total ordering."""
    options = ((current_title, current_tokens), (new_title, new_tokens))
    return max(
        options,
        key=lambda option: (
            weighted_size(frozenset(option[1])),
            -len(option[0]),
            fingerprint(option[0]),
            option[0],
        ),
    )


class StoryClusteringService:
    """Assign the oldest unclustered items to recent plausible stories."""

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self._session = session
        self._settings = settings

    async def cluster_pending(self, limit: int) -> ClusteringReport:
        """Cluster one bounded batch inside the caller-owned transaction."""
        if not await self._acquire_lock():
            logger.debug("clustering_already_running")
            return ClusteringReport()

        limit = max(1, min(limit, self._settings.clustering_batch_limit))
        items = await self._fetch_pending(limit)
        report = ClusteringReport(processed=len(items))

        for item in items:
            candidates, truncated = await self._find_candidates(item)
            report.candidate_sets_truncated += int(truncated)
            candidate = candidates[0] if candidates else None

            if candidate is None:
                story = self._new_story(item)
                self._session.add(story)
                await self._session.flush()
                report.stories_created += 1
                report.created_story_ids.append(story.id)
            else:
                story = candidate.story
                self._update_story(story, item, candidate.source_ids)
                report.stories_updated += 1
                if story.id not in report.updated_story_ids:
                    report.updated_story_ids.append(story.id)

            item.story_id = story.id
            matches = classify_topics(item.title, item.content)
            report.topic_links_touched += await self._attach_topics(story.id, matches)
            report.assigned += 1
            # Candidate queries must see assignments made earlier in this batch.
            await self._session.flush()

        if report.processed:
            logger.info(
                "normalized_items_clustered",
                extra={
                    "processed": report.processed,
                    "assigned": report.assigned,
                    "stories_created": report.stories_created,
                    "stories_updated": report.stories_updated,
                    "topic_links_touched": report.topic_links_touched,
                    "candidate_sets_truncated": report.candidate_sets_truncated,
                },
            )
        return report

    async def _acquire_lock(self) -> bool:
        result = await self._session.execute(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": CLUSTERING_LOCK_KEY}
        )
        return bool(result.scalar_one())

    async def _fetch_pending(self, limit: int) -> list[NormalizedItem]:
        query = (
            select(NormalizedItem)
            .where(NormalizedItem.story_id.is_(None))
            .order_by(NormalizedItem.published_at, NormalizedItem.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list((await self._session.execute(query)).scalars())

    async def _find_candidates(
        self, item: NormalizedItem
    ) -> tuple[list[StoryCandidate], bool]:
        if not item.title_tokens and item.url_hash is None:
            return [], False

        window = timedelta(hours=self._settings.clustering_window_hours)
        row_limit = self._settings.clustering_max_candidates
        matches = []
        if item.title_tokens:
            matches.append(Story.title_tokens.overlap(item.title_tokens))
        if item.url_hash is not None:
            stories_with_url = select(NormalizedItem.story_id).where(
                NormalizedItem.url_hash == item.url_hash,
                NormalizedItem.story_id.is_not(None),
            )
            matches.append(Story.id.in_(stories_with_url))
        query = (
            select(Story)
            .where(
                Story.last_activity_at >= item.published_at - window,
                Story.last_activity_at <= item.published_at + window,
                or_(*matches),
            )
            .order_by(Story.last_activity_at.desc(), Story.id)
            .limit(row_limit + 1)
        )
        rows = list((await self._session.execute(query)).scalars())
        truncated = len(rows) > row_limit
        stories = rows[:row_limit]
        if not stories:
            return [], truncated

        sources: dict[uuid.UUID, set[uuid.UUID]] = {story.id: set() for story in stories}
        source_rows = await self._session.execute(
            select(NormalizedItem.story_id, NormalizedItem.source_id)
            .where(NormalizedItem.story_id.in_(sources))
            .distinct()
        )
        for story_id, source_id in source_rows:
            if story_id is not None:
                sources[story_id].add(source_id)

        exact_url_story_ids: set[uuid.UUID] = set()
        if item.url_hash is not None:
            exact_rows = await self._session.execute(
                select(NormalizedItem.story_id)
                .where(
                    NormalizedItem.story_id.in_(sources),
                    NormalizedItem.url_hash == item.url_hash,
                )
                .distinct()
            )
            exact_url_story_ids = {
                story_id for story_id in exact_rows.scalars() if story_id is not None
            }

        item_signature = Signature.of(item)
        scored: list[StoryCandidate] = []
        for story in stories:
            source_ids = frozenset(sources[story.id])
            score = (
                1.0
                if story.id in exact_url_story_ids
                else similarity(
                    item_signature,
                    Signature(
                        title_fingerprint=fingerprint(story.title),
                        title_tokens=frozenset(story.title_tokens),
                        published_at=story.last_activity_at,
                    ),
                    window=window,
                )
            )
            threshold = (
                self._settings.clustering_same_source_threshold
                if source_ids == {item.source_id}
                else self._settings.clustering_similarity_threshold
            )
            if score >= threshold:
                scored.append(StoryCandidate(story, source_ids, score))

        scored.sort(
            key=lambda candidate: (
                -candidate.score,
                -candidate.story.sources_count,
                candidate.story.first_seen_at,
                candidate.story.id,
            )
        )
        return scored, truncated

    @staticmethod
    def _new_story(item: NormalizedItem) -> Story:
        return Story(
            title=item.title,
            title_tokens=item.title_tokens,
            first_seen_at=item.published_at,
            last_activity_at=item.published_at,
            items_count=1,
            sources_count=1,
            engagement=item_engagement(item),
        )

    @staticmethod
    def _update_story(
        story: Story, item: NormalizedItem, source_ids: frozenset[uuid.UUID]
    ) -> None:
        story.title, story.title_tokens = representative_title(
            story.title, story.title_tokens, item.title, item.title_tokens
        )
        story.first_seen_at = min(story.first_seen_at, item.published_at)
        story.last_activity_at = max(story.last_activity_at, item.published_at)
        story.items_count += 1
        story.sources_count += int(item.source_id not in source_ids)
        story.engagement += item_engagement(item)

    async def _attach_topics(self, story_id: uuid.UUID, matches: list[TopicMatch]) -> int:
        if not matches:
            return 0
        by_slug = {match.slug: match for match in matches}
        rows = await self._session.execute(
            select(Topic.id, Topic.slug).where(Topic.slug.in_(by_slug))
        )
        topic_ids = {slug: topic_id for topic_id, slug in rows}
        missing = set(by_slug) - set(topic_ids)
        if missing:
            raise RuntimeError(f"topic catalogue is missing: {', '.join(sorted(missing))}")

        values = [
            {
                "story_id": story_id,
                "topic_id": topic_ids[slug],
                "confidence": match.confidence,
            }
            for slug, match in by_slug.items()
        ]
        statement = pg_insert(StoryTopic).values(values)
        statement = statement.on_conflict_do_update(
            index_elements=[StoryTopic.story_id, StoryTopic.topic_id],
            set_={
                "confidence": func.greatest(
                    StoryTopic.confidence, statement.excluded.confidence
                )
            },
        )
        await self._session.execute(statement)
        return len(values)


def _unique_ids(values: list[uuid.UUID]) -> list[uuid.UUID]:
    return list(dict.fromkeys(values))
