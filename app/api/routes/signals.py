"""Public read API for stories, rankings, topics, sources and live events."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request, status
from fastapi.responses import StreamingResponse

from app.api.dependencies.database import DatabaseDep
from app.api.dependencies.events import EventBrokerDep
from app.api.dependencies.settings import SettingsDep
from app.api.pagination import (
    CursorError,
    PageCursor,
    decode_cursor,
    encode_score_cursor,
    encode_time_cursor,
)
from app.core.events import SubscriberLimitError, Subscription, format_sse
from app.domain.enums import StoryStatus
from app.domain.models import Source, Story
from app.repositories.stories import (
    ItemRow,
    SortKind,
    SourceCountRow,
    StoryDetailRow,
    StoryFilters,
    StoryListRow,
    StoryRepository,
    TopicCountRow,
    TopicRow,
)
from app.schemas.public import (
    RelatedItem,
    SourceRef,
    SourceResponse,
    StoryDetail,
    StoryPage,
    StorySummary,
    TopicRef,
    TopicResponse,
)

router = APIRouter(prefix="/v1", tags=["signals"])

Limit = Annotated[int | None, Query(ge=1, le=200)]
Cursor = Annotated[str | None, Query(max_length=512)]
Slug = Annotated[str | None, Query(min_length=1, max_length=80, pattern=r"^[a-z0-9-]+$")]


@router.get("/trends", response_model=StoryPage, summary="Stories ranked by current trend score")
async def trends(
    database: DatabaseDep,
    settings: SettingsDep,
    limit: Limit = None,
    cursor: Cursor = None,
    topic: Slug = None,
    source: Slug = None,
    status_filter: Annotated[StoryStatus | None, Query(alias="status")] = None,
    since: datetime | None = None,
) -> StoryPage:
    return await _list(
        database,
        settings,
        sort="trend",
        limit=limit,
        cursor=cursor,
        filters=StoryFilters(topic, source, status_filter, _aware_since(since)),
    )


@router.get("/rising", response_model=StoryPage, summary="Stories ranked by growth velocity")
async def rising(
    database: DatabaseDep,
    settings: SettingsDep,
    limit: Limit = None,
    cursor: Cursor = None,
    topic: Slug = None,
    source: Slug = None,
    since: datetime | None = None,
) -> StoryPage:
    return await _list(
        database,
        settings,
        sort="rising",
        limit=limit,
        cursor=cursor,
        filters=StoryFilters(topic, source, None, _aware_since(since)),
    )


@router.get("/stories", response_model=StoryPage, summary="Recent technology stories")
async def stories(
    database: DatabaseDep,
    settings: SettingsDep,
    limit: Limit = None,
    cursor: Cursor = None,
    topic: Slug = None,
    source: Slug = None,
    status_filter: Annotated[StoryStatus | None, Query(alias="status")] = None,
    since: datetime | None = None,
) -> StoryPage:
    return await _list(
        database,
        settings,
        sort="recent",
        limit=limit,
        cursor=cursor,
        filters=StoryFilters(topic, source, status_filter, _aware_since(since)),
    )


@router.get("/stories/{story_id}", response_model=StoryDetail, summary="One story and its evidence")
async def story_detail(
    story_id: uuid.UUID, database: DatabaseDep, settings: SettingsDep
) -> StoryDetail:
    async with database.session() as session:
        row = await StoryRepository(session).story_detail(
            story_id, item_limit=settings.api_story_items_limit
        )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="story not found")
    return _detail_response(row)


@router.get("/topics", response_model=list[TopicResponse], summary="Technology topic catalogue")
async def topics(database: DatabaseDep) -> list[TopicResponse]:
    async with database.session() as session:
        rows = await StoryRepository(session).list_topics()
    return [_topic_response(row) for row in rows]


@router.get(
    "/topics/{topic}/trends",
    response_model=StoryPage,
    summary="Trending stories in one topic",
)
async def topic_trends(
    topic: Annotated[str, Path(min_length=1, max_length=60, pattern=r"^[a-z0-9-]+$")],
    database: DatabaseDep,
    settings: SettingsDep,
    limit: Limit = None,
    cursor: Cursor = None,
) -> StoryPage:
    async with database.session() as session:
        repository = StoryRepository(session)
        if not await repository.topic_exists(topic):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="topic not found")
    return await _list(
        database,
        settings,
        sort="trend",
        limit=limit,
        cursor=cursor,
        filters=StoryFilters(topic=topic),
    )


@router.get("/sources", response_model=list[SourceResponse], summary="Configured signal sources")
async def sources(database: DatabaseDep) -> list[SourceResponse]:
    async with database.session() as session:
        rows = await StoryRepository(session).list_sources()
    return [_source_response(row) for row in rows]


@router.get("/search", response_model=StoryPage, summary="Search story and item headlines")
async def search(
    database: DatabaseDep,
    settings: SettingsDep,
    q: Annotated[str, Query(min_length=2, max_length=100)],
    limit: Limit = None,
    cursor: Cursor = None,
) -> StoryPage:
    query = q.strip()
    if len(query) < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="q must contain at least two non-whitespace characters",
        )
    return await _list(
        database,
        settings,
        sort="search",
        limit=limit,
        cursor=cursor,
        filters=StoryFilters(search=query),
    )


@router.get("/stream", summary="Live story and trend events")
async def stream(
    request: Request,
    broker: EventBrokerDep,
    settings: SettingsDep,
) -> StreamingResponse:
    try:
        subscription = broker.subscribe()
    except SubscriberLimitError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="live stream capacity reached",
        ) from exc
    return StreamingResponse(
        _event_stream(request, subscription, settings.sse_heartbeat_seconds),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


async def _event_stream(
    request: Request, subscription: Subscription, heartbeat_seconds: float
) -> AsyncIterator[str]:
    try:
        while not await request.is_disconnected():
            try:
                event = await asyncio.wait_for(
                    subscription.queue.get(), timeout=heartbeat_seconds
                )
                yield format_sse(event)
            except TimeoutError:
                yield ": keep-alive\n\n"
    finally:
        subscription.close()


async def _list(
    database: DatabaseDep,
    settings: SettingsDep,
    *,
    sort: SortKind,
    limit: int | None,
    cursor: str | None,
    filters: StoryFilters,
) -> StoryPage:
    limit = limit or settings.api_default_limit
    if limit > settings.api_max_limit:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"limit must be at most {settings.api_max_limit}",
        )
    decoded = _cursor(cursor, sort)
    async with database.session() as session:
        rows, has_more = await StoryRepository(session).list_stories(
            sort=sort,
            filters=filters,
            limit=limit,
            cursor=decoded,
        )
    next_cursor = _next_cursor(sort, rows[-1].story) if has_more and rows else None
    return StoryPage(items=[_story_response(row) for row in rows], next_cursor=next_cursor)


def _cursor(value: str | None, sort: SortKind) -> PageCursor | None:
    if value is None:
        return None
    try:
        return decode_cursor(value, sort)
    except CursorError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
        ) from exc


def _next_cursor(sort: SortKind, story: Story) -> str:
    if sort == "trend":
        return encode_score_cursor("trend", story.trend_score, story.id)
    if sort == "rising":
        return encode_score_cursor("rising", story.rising_score, story.id)
    kind: Literal["recent", "search"] = "search" if sort == "search" else "recent"
    return encode_time_cursor(kind, story.last_activity_at, story.id)


def _aware_since(value: datetime | None) -> datetime | None:
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="since must include a timezone",
        )
    return value


def _topic_ref(row: TopicRow) -> TopicRef:
    return TopicRef(slug=row.slug, name=row.name, confidence=row.confidence)


def _source_ref(source: Source) -> SourceRef:
    return SourceRef(slug=source.slug, name=source.name, kind=source.kind)


def _story_response(row: StoryListRow) -> StorySummary:
    story = row.story
    return StorySummary(
        id=story.id,
        title=story.title,
        first_seen=story.first_seen_at,
        last_seen=story.last_activity_at,
        items_count=story.items_count,
        sources_count=story.sources_count,
        source_kinds_count=row.source_kinds_count,
        engagement=story.engagement,
        trend_score=story.trend_score,
        rising_score=story.rising_score,
        status=story.status,
        topics=[_topic_ref(topic) for topic in row.topics],
    )


def _item_response(row: ItemRow) -> RelatedItem:
    item = row.item
    return RelatedItem(
        id=item.id,
        title=item.title,
        url=item.url,
        author=item.author,
        published_at=item.published_at,
        likes=item.likes,
        comments=item.comments,
        shares=item.shares,
        score=item.score,
        source=_source_ref(row.source),
    )


def _detail_response(row: StoryDetailRow) -> StoryDetail:
    summary = _story_response(row.summary)
    return StoryDetail(
        **summary.model_dump(),
        summary=row.summary.story.summary,
        sources=[_source_ref(source) for source in row.sources],
        related_items=[_item_response(item) for item in row.items],
        related_items_truncated=row.items_truncated,
    )


def _topic_response(row: TopicCountRow) -> TopicResponse:
    return TopicResponse(
        id=row.topic.id,
        slug=row.topic.slug,
        name=row.topic.name,
        description=row.topic.description,
        stories_count=row.stories_count,
    )


def _source_response(row: SourceCountRow) -> SourceResponse:
    return SourceResponse(
        id=row.source.id,
        slug=row.source.slug,
        name=row.source.name,
        kind=row.source.kind,
        enabled=row.source.enabled,
        last_polled_at=row.source.last_polled_at,
        items_count=row.items_count,
        stories_count=row.stories_count,
    )
