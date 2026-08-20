"""Bounded public reads for stories and their related catalogue data."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Select

from app.api.pagination import PageCursor, ScoreCursor, TimeCursor
from app.domain.enums import StoryStatus
from app.domain.models import NormalizedItem, Source, Story, StoryTopic, Topic

SortKind = Literal["trend", "rising", "recent", "search"]


@dataclass(frozen=True, slots=True)
class StoryFilters:
    topic: str | None = None
    source: str | None = None
    status: StoryStatus | None = None
    since: datetime | None = None
    search: str | None = None


@dataclass(frozen=True, slots=True)
class TopicRow:
    slug: str
    name: str
    confidence: float


@dataclass(frozen=True, slots=True)
class StoryListRow:
    story: Story
    source_kinds_count: int
    topics: tuple[TopicRow, ...]


@dataclass(frozen=True, slots=True)
class ItemRow:
    item: NormalizedItem
    source: Source


@dataclass(frozen=True, slots=True)
class StoryDetailRow:
    summary: StoryListRow
    sources: tuple[Source, ...]
    items: tuple[ItemRow, ...]
    items_truncated: bool


@dataclass(frozen=True, slots=True)
class TopicCountRow:
    topic: Topic
    stories_count: int


@dataclass(frozen=True, slots=True)
class SourceCountRow:
    source: Source
    items_count: int
    stories_count: int


class StoryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_stories(
        self,
        *,
        sort: SortKind,
        filters: StoryFilters,
        limit: int,
        cursor: PageCursor | None,
    ) -> tuple[list[StoryListRow], bool]:
        conditions = self._conditions(filters)
        query = select(Story).where(*conditions)
        query = self._ordered(query, sort, cursor).limit(limit + 1)
        stories = list((await self._session.execute(query)).scalars())
        has_more = len(stories) > limit
        stories = stories[:limit]
        return await self._enrich(stories), has_more

    async def story_detail(self, story_id: uuid.UUID, *, item_limit: int) -> StoryDetailRow | None:
        story = await self._session.get(Story, story_id)
        if story is None:
            return None
        summary = (await self._enrich([story]))[0]

        source_result = await self._session.execute(
            select(Source)
            .join(NormalizedItem, NormalizedItem.source_id == Source.id)
            .where(NormalizedItem.story_id == story_id)
            .distinct()
            .order_by(Source.name, Source.id)
        )
        sources = tuple(source_result.scalars())

        item_result = await self._session.execute(
            select(NormalizedItem, Source)
            .join(Source, Source.id == NormalizedItem.source_id)
            .where(NormalizedItem.story_id == story_id)
            .order_by(NormalizedItem.published_at.desc(), NormalizedItem.id)
            .limit(item_limit + 1)
        )
        item_rows = [ItemRow(item, source) for item, source in item_result]
        truncated = len(item_rows) > item_limit
        return StoryDetailRow(summary, sources, tuple(item_rows[:item_limit]), truncated)

    async def list_topics(self) -> list[TopicCountRow]:
        result = await self._session.execute(
            select(Topic, func.count(StoryTopic.story_id))
            .outerjoin(StoryTopic, StoryTopic.topic_id == Topic.id)
            .group_by(Topic.id)
            .order_by(Topic.name)
        )
        return [TopicCountRow(topic, int(count)) for topic, count in result]

    async def topic_exists(self, slug: str) -> bool:
        result = await self._session.execute(select(Topic.id).where(Topic.slug == slug))
        return result.scalar_one_or_none() is not None

    async def list_sources(self) -> list[SourceCountRow]:
        result = await self._session.execute(
            select(
                Source,
                func.count(NormalizedItem.id),
                func.count(func.distinct(NormalizedItem.story_id)),
            )
            .outerjoin(NormalizedItem, NormalizedItem.source_id == Source.id)
            .group_by(Source.id)
            .order_by(Source.name)
        )
        return [
            SourceCountRow(source, int(items_count), int(stories_count))
            for source, items_count, stories_count in result
        ]

    def _conditions(self, filters: StoryFilters) -> list[ColumnElement[bool]]:
        conditions: list[ColumnElement[bool]] = []
        if filters.status is not None:
            conditions.append(Story.status == filters.status)
        if filters.since is not None:
            conditions.append(Story.last_activity_at >= filters.since)
        if filters.topic is not None:
            topic_stories = (
                select(StoryTopic.story_id)
                .join(Topic, Topic.id == StoryTopic.topic_id)
                .where(Topic.slug == filters.topic)
            )
            conditions.append(Story.id.in_(topic_stories))
        if filters.source is not None:
            source_stories = (
                select(NormalizedItem.story_id)
                .join(Source, Source.id == NormalizedItem.source_id)
                .where(Source.slug == filters.source, NormalizedItem.story_id.is_not(None))
            )
            conditions.append(Story.id.in_(source_stories))
        if filters.search is not None:
            item_matches = select(NormalizedItem.story_id).where(
                NormalizedItem.story_id.is_not(None),
                NormalizedItem.title.icontains(filters.search, autoescape=True),
            )
            conditions.append(
                or_(
                    Story.title.icontains(filters.search, autoescape=True),
                    Story.id.in_(item_matches),
                )
            )
        return conditions

    @staticmethod
    def _ordered(
        query: Select[tuple[Story]], sort: SortKind, cursor: PageCursor | None
    ) -> Select[tuple[Story]]:
        if sort in {"trend", "rising"}:
            score_column = Story.trend_score if sort == "trend" else Story.rising_score
            if cursor is not None:
                if not isinstance(cursor, ScoreCursor):
                    raise ValueError(f"{sort} ordering requires a score cursor")
                query = query.where(
                    or_(
                        score_column < cursor.score,
                        and_(score_column == cursor.score, Story.id > cursor.story_id),
                    )
                )
            return query.order_by(score_column.desc(), Story.id)

        if cursor is not None:
            if not isinstance(cursor, TimeCursor):
                raise ValueError(f"{sort} ordering requires a time cursor")
            query = query.where(
                or_(
                    Story.last_activity_at < cursor.at,
                    and_(Story.last_activity_at == cursor.at, Story.id > cursor.story_id),
                )
            )
        return query.order_by(Story.last_activity_at.desc(), Story.id)

    async def _enrich(self, stories: list[Story]) -> list[StoryListRow]:
        if not stories:
            return []
        story_ids = [story.id for story in stories]
        topic_result = await self._session.execute(
            select(StoryTopic.story_id, Topic.slug, Topic.name, StoryTopic.confidence)
            .join(Topic, Topic.id == StoryTopic.topic_id)
            .where(StoryTopic.story_id.in_(story_ids))
            .order_by(Topic.slug)
        )
        topics: dict[uuid.UUID, list[TopicRow]] = {story_id: [] for story_id in story_ids}
        for story_id, slug, name, confidence in topic_result:
            topics[story_id].append(TopicRow(slug, name, confidence))

        kind_result = await self._session.execute(
            select(NormalizedItem.story_id, func.count(func.distinct(Source.kind)))
            .join(Source, Source.id == NormalizedItem.source_id)
            .where(NormalizedItem.story_id.in_(story_ids))
            .group_by(NormalizedItem.story_id)
        )
        kind_counts = {
            story_id: int(count)
            for story_id, count in kind_result
            if story_id is not None
        }
        return [
            StoryListRow(story, kind_counts.get(story.id, 0), tuple(topics[story.id]))
            for story in stories
        ]
