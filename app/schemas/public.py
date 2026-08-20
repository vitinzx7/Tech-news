"""Stable public response shapes; internal ORM rows never cross this boundary."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.domain.enums import SourceKind, StoryStatus


class TopicRef(BaseModel):
    slug: str
    name: str
    confidence: float = Field(ge=0, le=1)


class SourceRef(BaseModel):
    slug: str
    name: str
    kind: SourceKind


class StorySummary(BaseModel):
    id: uuid.UUID
    title: str
    first_seen: datetime
    last_seen: datetime
    items_count: int = Field(ge=0)
    sources_count: int = Field(ge=0)
    source_kinds_count: int = Field(ge=0)
    engagement: int = Field(ge=0)
    trend_score: float = Field(ge=0, le=100)
    rising_score: float = Field(ge=0, le=100)
    status: StoryStatus
    topics: list[TopicRef]


class StoryPage(BaseModel):
    items: list[StorySummary]
    next_cursor: str | None = None


class RelatedItem(BaseModel):
    id: uuid.UUID
    title: str
    url: str | None
    author: str | None
    published_at: datetime
    likes: int | None = Field(default=None, ge=0)
    comments: int | None = Field(default=None, ge=0)
    shares: int | None = Field(default=None, ge=0)
    score: int | None = Field(default=None, ge=0)
    source: SourceRef


class StoryDetail(StorySummary):
    summary: str | None
    sources: list[SourceRef]
    related_items: list[RelatedItem]
    related_items_truncated: bool


class TopicResponse(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    description: str | None
    stories_count: int = Field(ge=0)


class SourceResponse(BaseModel):
    id: uuid.UUID
    slug: str
    name: str
    kind: SourceKind
    enabled: bool
    last_polled_at: datetime | None
    items_count: int = Field(ge=0)
    stories_count: int = Field(ge=0)
