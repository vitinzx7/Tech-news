"""Public API contracts against a transaction-bound PostgreSQL session."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.database import get_database
from app.core.config import Settings
from app.domain.enums import SourceKind, StoryStatus
from app.domain.models import NormalizedItem, Source, Story, StoryTopic, Topic
from app.main import create_app
from app.services.tokenization import fingerprint, tokenize
from tests.factories import NOW, make_normalized_item, make_raw_item, make_source, make_story

pytestmark = pytest.mark.db


class BoundDatabase:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        yield self._session


@pytest.fixture
def api_app(session: AsyncSession, settings: Settings) -> FastAPI:
    test_settings = settings.model_copy(update={"sse_max_subscribers": 1})
    app = create_app(test_settings)
    app.dependency_overrides[get_database] = lambda: BoundDatabase(session)
    return app


@pytest.fixture
async def api_client(api_app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=api_app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


@dataclass(frozen=True, slots=True)
class Dataset:
    stories: tuple[Story, Story, Story]
    sources: tuple[Source, Source, Source]


async def _topic(session: AsyncSession, slug: str) -> Topic:
    return (
        await session.execute(select(Topic).where(Topic.slug == slug))
    ).scalar_one()


async def _add_item(
    session: AsyncSession,
    story: Story,
    source: Source,
    marker: str,
    title: str,
) -> NormalizedItem:
    raw = make_raw_item(
        source,
        external_id=marker,
        title=title,
        url=f"https://example.test/{source.slug}/{marker}",
        published_at=story.last_activity_at,
    )
    item = make_normalized_item(
        raw,
        story_id=story.id,
        title=title,
        title_fingerprint=fingerprint(title),
        title_tokens=tokenize(title),
        url=f"https://example.test/{source.slug}/{marker}",
        url_hash=fingerprint(f"{source.slug} {marker}"),
        published_at=story.last_activity_at,
    )
    session.add_all([raw, item])
    return item


@pytest.fixture
async def dataset(session: AsyncSession) -> Dataset:
    sources = (
        make_source(kind=SourceKind.SOCIAL, name="Forum Source"),
        make_source(kind=SourceKind.DEVELOPMENT, name="Development Source"),
        make_source(kind=SourceKind.NEWS, name="News Source"),
    )
    stories = (
        make_story(
            title="Python 3.14 released",
            summary="The Python release reached several independent sources.",
            first_seen_at=NOW - timedelta(hours=2),
            last_activity_at=NOW,
            items_count=2,
            sources_count=2,
            engagement=500,
            trend_score=90,
            rising_score=30,
            status=StoryStatus.TRENDING,
        ),
        make_story(
            title="Cloud security startup grows",
            first_seen_at=NOW - timedelta(hours=3),
            last_activity_at=NOW - timedelta(hours=1),
            items_count=1,
            sources_count=1,
            engagement=200,
            trend_score=70,
            rising_score=95,
            status=StoryStatus.RISING,
        ),
        make_story(
            title="Linux hardware update",
            first_seen_at=NOW - timedelta(days=2),
            last_activity_at=NOW - timedelta(days=1),
            items_count=1,
            sources_count=1,
            engagement=20,
            trend_score=50,
            rising_score=40,
            status=StoryStatus.STABLE,
        ),
    )
    session.add_all([*sources, *stories])
    await session.flush()
    await _add_item(session, stories[0], sources[0], "python-forum", "Python 3.14 released")
    await _add_item(
        session,
        stories[0],
        sources[1],
        "python-dev",
        "CPython reaches production readiness",
    )
    await _add_item(session, stories[1], sources[2], "startup", "Cloud startup seed round")
    await _add_item(session, stories[2], sources[2], "linux", "Linux hardware update")

    programming = await _topic(session, "programming")
    cybersecurity = await _topic(session, "cybersecurity")
    cloud = await _topic(session, "cloud")
    session.add_all(
        [
            StoryTopic(story_id=stories[0].id, topic_id=programming.id, confidence=0.9),
            StoryTopic(story_id=stories[1].id, topic_id=cybersecurity.id, confidence=0.8),
            StoryTopic(story_id=stories[1].id, topic_id=cloud.id, confidence=0.9),
        ]
    )
    await session.flush()
    return Dataset(stories, sources)


async def test_trends_are_ranked_and_cursor_does_not_repeat_rows(
    api_client: AsyncClient, dataset: Dataset
) -> None:
    first = await api_client.get("/v1/trends", params={"limit": 2})
    first_body = first.json()
    second = await api_client.get(
        "/v1/trends", params={"limit": 2, "cursor": first_body["next_cursor"]}
    )

    assert first.status_code == 200
    assert [item["id"] for item in first_body["items"]] == [
        str(dataset.stories[0].id),
        str(dataset.stories[1].id),
    ]
    assert [item["id"] for item in second.json()["items"]] == [
        str(dataset.stories[2].id)
    ]


async def test_rising_recent_and_filters_use_the_expected_axes(
    api_client: AsyncClient, dataset: Dataset
) -> None:
    rising = await api_client.get("/v1/rising")
    recent = await api_client.get("/v1/stories")
    filtered = await api_client.get(
        "/v1/trends",
        params={
            "topic": "cybersecurity",
            "source": dataset.sources[2].slug,
            "status": "rising",
            "since": (NOW - timedelta(hours=2)).isoformat(),
        },
    )

    assert rising.json()["items"][0]["id"] == str(dataset.stories[1].id)
    assert recent.json()["items"][0]["id"] == str(dataset.stories[0].id)
    assert [item["id"] for item in filtered.json()["items"]] == [
        str(dataset.stories[1].id)
    ]


async def test_story_detail_exposes_evidence_but_not_internal_payloads(
    api_client: AsyncClient, dataset: Dataset
) -> None:
    response = await api_client.get(f"/v1/stories/{dataset.stories[0].id}")
    body = response.json()

    assert response.status_code == 200
    assert body["summary"].startswith("The Python release")
    assert body["source_kinds_count"] == 2
    assert len(body["sources"]) == 2
    assert len(body["related_items"]) == 2
    assert "raw_metadata" not in body["related_items"][0]
    assert "content" not in body["related_items"][0]
    assert "config" not in body["sources"][0]


async def test_topics_sources_and_topic_ranking_have_public_counts(
    api_client: AsyncClient, dataset: Dataset
) -> None:
    topics = (await api_client.get("/v1/topics")).json()
    sources = (await api_client.get("/v1/sources")).json()
    programming = await api_client.get("/v1/topics/programming/trends")

    topic = next(row for row in topics if row["slug"] == "programming")
    source = next(row for row in sources if row["id"] == str(dataset.sources[0].id))
    assert topic["stories_count"] == 1
    assert source["items_count"] == 1
    assert "config" not in source and "weight" not in source
    assert programming.json()["items"][0]["id"] == str(dataset.stories[0].id)


async def test_search_matches_member_headlines_case_insensitively(
    api_client: AsyncClient, dataset: Dataset
) -> None:
    response = await api_client.get("/v1/search", params={"q": "PRODUCTION READINESS"})

    assert [item["id"] for item in response.json()["items"]] == [
        str(dataset.stories[0].id)
    ]


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/v1/trends", {"limit": 101}),
        ("/v1/trends", {"cursor": "garbage"}),
        ("/v1/search", {"q": "  "}),
        ("/v1/trends", {"since": "2026-08-20T12:00:00"}),
    ],
)
async def test_invalid_public_inputs_return_422(
    api_client: AsyncClient, dataset: Dataset, path: str, params: dict[str, str | int]
) -> None:
    del dataset
    response = await api_client.get(path, params=params)

    assert response.status_code == 422


async def test_missing_story_and_topic_return_404(
    api_client: AsyncClient, dataset: Dataset
) -> None:
    del dataset
    story = await api_client.get("/v1/stories/00000000-0000-0000-0000-000000000001")
    topic = await api_client.get("/v1/topics/not-a-topic/trends")

    assert story.status_code == 404
    assert topic.status_code == 404


async def test_stream_refuses_clients_after_its_bounded_capacity(
    api_app: FastAPI, api_client: AsyncClient
) -> None:
    subscription = api_app.state.events.subscribe()
    try:
        response = await api_client.get("/v1/stream")
    finally:
        subscription.close()

    assert response.status_code == 503


async def test_openapi_lists_the_complete_public_surface(api_client: AsyncClient) -> None:
    paths = (await api_client.get("/openapi.json")).json()["paths"]

    assert {
        "/v1/trends",
        "/v1/rising",
        "/v1/stories",
        "/v1/stories/{story_id}",
        "/v1/topics",
        "/v1/topics/{topic}/trends",
        "/v1/sources",
        "/v1/search",
        "/v1/stream",
    } <= set(paths)
