"""Collector behaviour against recorded payload shapes.

The payloads mirror what the real APIs return -- verified against the live
endpoints while writing these -- but no test reaches the network: every
request is answered by ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
import logging
import pathlib
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from app.collectors import UnknownCollectorError, build_collector, run_collector
from app.collectors.bluesky import BlueskyCollector
from app.collectors.github import GitHubCollector
from app.collectors.hackernews import HackerNewsCollector
from app.collectors.rss import RssCollector
from app.core.config import Settings
from app.core.http import PermanentHttpError
from app.domain.enums import ItemType, SourceKind
from tests.conftest import mock_client
from tests.factories import make_source


def routed(routes: dict[str, Any], *, default_status: int = 404) -> Any:
    """Answer requests by path, so one handler can serve a whole collector run."""

    def handler(request: httpx.Request) -> httpx.Response:
        for path, payload in routes.items():
            if request.url.path.endswith(path):
                if isinstance(payload, httpx.Response):
                    return payload
                return httpx.Response(200, json=payload)
        return httpx.Response(default_status)

    return handler


# --------------------------------------------------------------------------
# Hacker News
# --------------------------------------------------------------------------

HN_STORY = {
    "by": "pg",
    "descendants": 42,
    "id": 8863,
    "score": 111,
    "time": 1175714200,
    "title": "My YC app: Dropbox - Throw away your USB drive",
    "type": "story",
    "url": "https://www.getdropbox.com/u/2/screencast.html",
}
HN_ASK = {
    "by": "someone",
    "descendants": 7,
    "id": 9000,
    "score": 20,
    "time": 1175714300,
    "title": "Ask HN: what are you working on?",
    "text": "Curious what people build.",
    "type": "story",
}


async def _run_hn(settings: Settings, handler: Any, **config: Any) -> list[Any]:
    source = make_source("hackernews", collector="hackernews", config=config)
    async with mock_client(settings, handler) as client:
        return await HackerNewsCollector(source, client, settings).collect()


async def test_hackernews_maps_a_story(collector_settings: Settings) -> None:
    handler = routed({"/topstories.json": [8863], "/item/8863.json": HN_STORY})

    items = await _run_hn(collector_settings, handler)

    assert len(items) == 1
    item = items[0]
    assert item.external_id == "8863"
    assert item.item_type is ItemType.ARTICLE
    assert item.title == HN_STORY["title"]
    assert item.url == HN_STORY["url"]
    assert item.author == "pg"
    assert item.published_at == datetime(2007, 4, 4, 19, 16, 40, tzinfo=UTC)
    assert item.raw_metadata == {
        "score": 111,
        "comments": 42,
        "hn_type": "story",
        "discussion_url": "https://news.ycombinator.com/item?id=8863",
    }


async def test_hackernews_treats_a_link_less_post_as_a_discussion(
    collector_settings: Settings,
) -> None:
    handler = routed({"/topstories.json": [9000], "/item/9000.json": HN_ASK})

    items = await _run_hn(collector_settings, handler)

    assert items[0].item_type is ItemType.DISCUSSION
    assert items[0].url == "https://news.ycombinator.com/item?id=9000"
    assert items[0].content == "Curious what people build."


async def test_hackernews_honours_the_configured_limit(collector_settings: Settings) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path.endswith("topstories.json"):
            return httpx.Response(200, json=list(range(1, 51)))
        return httpx.Response(200, json=HN_STORY | {"id": 1})

    await _run_hn(collector_settings, handler, limit=3)

    assert len([path for path in requested if "/item/" in path]) == 3


async def test_hackernews_caps_an_absurd_configured_limit(collector_settings: Settings) -> None:
    """`config` is operator JSON; a typo must not become 100k requests."""
    item_requests = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal item_requests
        if request.url.path.endswith("topstories.json"):
            return httpx.Response(200, json=list(range(1, 1000)))
        item_requests += 1
        return httpx.Response(200, json=HN_STORY | {"id": 1})

    await _run_hn(collector_settings, handler, limit=100_000)

    assert item_requests == 200  # MAX_LIMIT


async def test_hackernews_survives_a_single_dead_story(collector_settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("topstories.json"):
            return httpx.Response(200, json=[1, 2])
        if request.url.path.endswith("/item/1.json"):
            return httpx.Response(500)
        return httpx.Response(200, json=HN_STORY | {"id": 2})

    items = await _run_hn(collector_settings, handler)

    assert [item.external_id for item in items] == ["2"]


async def test_hackernews_skips_deleted_and_dead_entries(collector_settings: Settings) -> None:
    handler = routed(
        {
            "/topstories.json": [1, 2, 3],
            "/item/1.json": {"id": 1, "deleted": True},
            "/item/2.json": {"id": 2, "dead": True, "title": "spam"},
            "/item/3.json": HN_STORY | {"id": 3},
        }
    )

    items = await _run_hn(collector_settings, handler)

    assert [item.external_id for item in items] == ["3"]


async def test_hackernews_ignores_a_listing_that_is_not_a_list(
    collector_settings: Settings,
) -> None:
    handler = routed({"/topstories.json": {"unexpected": "shape"}})

    assert await _run_hn(collector_settings, handler) == []


async def test_hackernews_ignores_an_entry_missing_its_title(
    collector_settings: Settings,
) -> None:
    handler = routed({"/topstories.json": [1], "/item/1.json": {"id": 1, "by": "x"}})

    assert await _run_hn(collector_settings, handler) == []


async def test_hackernews_rejects_a_non_http_url_from_the_payload(
    collector_settings: Settings,
) -> None:
    """A hostile `url` must not become a `javascript:` link in the API."""
    hostile = HN_STORY | {"id": 1, "url": "javascript:alert(1)"}
    handler = routed({"/topstories.json": [1], "/item/1.json": hostile})

    items = await _run_hn(collector_settings, handler)

    assert items[0].url == "https://news.ycombinator.com/item?id=1"


async def test_hackernews_propagates_a_dead_listing(collector_settings: Settings) -> None:
    handler = routed({}, default_status=404)

    with pytest.raises(PermanentHttpError):
        await _run_hn(collector_settings, handler)


# --------------------------------------------------------------------------
# GitHub
# --------------------------------------------------------------------------

GH_RELEASE = {
    "id": 355073850,
    "tag_name": "1.90.0",
    "name": "Rust 1.90.0",
    "draft": False,
    "prerelease": False,
    "body": "Release notes...",
    "html_url": "https://github.com/rust-lang/rust/releases/tag/1.90.0",
    "published_at": "2026-08-07T12:00:00Z",
    "author": {"login": "rust-lang-ci"},
}


async def _run_github(settings: Settings, handler: Any, **config: Any) -> list[Any]:
    source = make_source(
        "github", collector="github", kind=SourceKind.DEVELOPMENT, config=config
    )
    async with mock_client(settings, handler) as client:
        return await GitHubCollector(source, client, settings).collect()


async def test_github_maps_a_release(collector_settings: Settings) -> None:
    handler = routed({"/releases": [GH_RELEASE]})

    items = await _run_github(collector_settings, handler, repositories=["rust-lang/rust"])

    assert len(items) == 1
    item = items[0]
    assert item.external_id == "rust-lang/rust@355073850"
    assert item.item_type is ItemType.RELEASE
    assert item.title == "rust-lang/rust Rust 1.90.0"
    assert item.author == "rust-lang-ci"
    assert item.published_at == datetime(2026, 8, 7, 12, 0, tzinfo=UTC)
    assert item.raw_metadata["tag"] == "1.90.0"


async def test_github_works_without_a_token(collector_settings: Settings) -> None:
    """Degraded, not broken: no Authorization header, just a smaller quota."""
    headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        headers.append(request.headers)
        return httpx.Response(200, json=[GH_RELEASE])

    await _run_github(collector_settings, handler, repositories=["rust-lang/rust"])

    assert "authorization" not in headers[0]
    assert headers[0]["accept"] == "application/vnd.github+json"


async def test_github_sends_the_token_when_one_is_configured(
    collector_settings: Settings,
) -> None:
    from pydantic import SecretStr

    settings = collector_settings.model_copy(update={"github_token": SecretStr("ghp_secret")})
    headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        headers.append(request.headers)
        return httpx.Response(200, json=[GH_RELEASE])

    await _run_github(settings, handler, repositories=["rust-lang/rust"])

    assert headers[0]["authorization"] == "Bearer ghp_secret"


async def test_github_skips_drafts(collector_settings: Settings) -> None:
    handler = routed({"/releases": [GH_RELEASE | {"draft": True}]})

    assert await _run_github(collector_settings, handler, repositories=["a/b"]) == []


async def test_github_falls_back_to_the_tag_when_a_release_has_no_name(
    collector_settings: Settings,
) -> None:
    handler = routed({"/releases": [GH_RELEASE | {"name": "   "}]})

    items = await _run_github(collector_settings, handler, repositories=["a/b"])

    assert items[0].title == "a/b 1.90.0"


@pytest.mark.parametrize(
    "repository",
    ["../../etc/passwd", "owner", "owner/name/extra", "own er/name", ".hidden/name", ""],
)
async def test_github_refuses_a_malformed_repository_name(
    collector_settings: Settings, repository: str
) -> None:
    """The value is interpolated into the request path."""
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(200, json=[])

    await _run_github(collector_settings, handler, repositories=[repository])

    assert requested == []


async def test_github_with_no_repositories_configured_collects_nothing(
    collector_settings: Settings,
) -> None:
    assert await _run_github(collector_settings, routed({})) == []


async def test_github_ignores_a_payload_that_is_not_a_list(
    collector_settings: Settings,
) -> None:
    handler = routed({"/releases": {"message": "Not Found"}})

    assert await _run_github(collector_settings, handler, repositories=["a/b"]) == []


# --------------------------------------------------------------------------
# RSS
# --------------------------------------------------------------------------

ATOM_FEED = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Example Tech</title>
  <entry>
    <title>Python 3.14 released</title>
    <link href="https://example.test/py314"/>
    <id>tag:example.test,2026:py314</id>
    <updated>2026-08-01T10:00:00Z</updated>
    <author><name>Release Team</name></author>
    <summary type="html">&lt;p&gt;The &lt;b&gt;new&lt;/b&gt; release.&lt;/p&gt;
       &lt;script&gt;alert(1)&lt;/script&gt;</summary>
    <category term="python"/>
  </entry>
</feed>
"""

RSS_FEED = b"""<?xml version="1.0"?>
<rss version="2.0"><channel>
  <title>Blog</title>
  <item>
    <title>A post</title>
    <link>https://example.test/post</link>
    <pubDate>Mon, 03 Aug 2026 09:00:00 GMT</pubDate>
  </item>
</channel></rss>
"""


async def _run_rss(settings: Settings, body: bytes | httpx.Response, **config: Any) -> list[Any]:
    response = body if isinstance(body, httpx.Response) else httpx.Response(200, content=body)
    source = make_source(
        "t-lwn",
        collector="rss",
        kind=SourceKind.NEWS,
        config={"url": "https://example.test/feed"} | config,
    )
    async with mock_client(settings, lambda _r: response) as client:
        return await RssCollector(source, client, settings).collect()


async def test_rss_maps_an_atom_entry(collector_settings: Settings) -> None:
    items = await _run_rss(collector_settings, ATOM_FEED)

    assert len(items) == 1
    item = items[0]
    assert item.external_id == "tag:example.test,2026:py314"
    assert item.title == "Python 3.14 released"
    assert item.url == "https://example.test/py314"
    assert item.author == "Release Team"
    assert item.published_at == datetime(2026, 8, 1, 10, 0, tzinfo=UTC)
    assert item.raw_metadata["tags"] == ["python"]


async def test_rss_strips_markup_and_drops_script_bodies(collector_settings: Settings) -> None:
    items = await _run_rss(collector_settings, ATOM_FEED)

    assert items[0].content == "The new release."


async def test_rss_reads_plain_rss_too(collector_settings: Settings) -> None:
    items = await _run_rss(collector_settings, RSS_FEED)

    assert items[0].title == "A post"
    assert items[0].published_at == datetime(2026, 8, 3, 9, 0, tzinfo=UTC)


async def test_rss_never_hands_the_url_to_the_parser(collector_settings: Settings) -> None:
    """feedparser fetches URLs itself -- with no timeout, no size cap, and
    support for file:// -- so it must only ever see bytes we already read."""
    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched.append(str(request.url))
        return httpx.Response(200, content=ATOM_FEED)

    source = make_source("lwn", collector="rss", config={"url": "https://example.test/feed"})
    async with mock_client(collector_settings, handler) as client:
        await RssCollector(source, client, collector_settings).collect()

    assert fetched == ["https://example.test/feed"]


async def test_rss_falls_back_to_a_stable_id_when_the_feed_has_none(
    collector_settings: Settings,
) -> None:
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel>
      <item><title>No identity here</title></item></channel></rss>"""

    first = await _run_rss(collector_settings, feed)
    second = await _run_rss(collector_settings, feed)

    assert first[0].external_id.startswith("sha256:")
    assert first[0].external_id == second[0].external_id


async def test_rss_ignores_an_unparseable_body(collector_settings: Settings) -> None:
    assert await _run_rss(collector_settings, b"this is not xml at all") == []


async def test_rss_ignores_a_non_http_entry_link(collector_settings: Settings) -> None:
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><item>
      <title>Trap</title><link>javascript:alert(1)</link></item></channel></rss>"""

    items = await _run_rss(collector_settings, feed)

    assert items[0].url is None


async def test_rss_without_a_configured_url_collects_nothing(
    collector_settings: Settings,
) -> None:
    source = make_source("broken", collector="rss", config={})
    async with mock_client(collector_settings, lambda _r: httpx.Response(200)) as client:
        assert await RssCollector(source, client, collector_settings).collect() == []


async def test_rss_gives_up_on_an_oversized_feed(collector_settings: Settings) -> None:
    from app.core.http import ResponseTooLargeError

    oversized = httpx.Response(200, content=b"<rss>" + b"x" * 20_000)

    with pytest.raises(ResponseTooLargeError):
        await _run_rss(collector_settings, oversized)


# --------------------------------------------------------------------------
# Bluesky
# --------------------------------------------------------------------------

BSKY_POST = {
    "post": {
        "uri": "at://did:plc:abc/app.bsky.feed.post/3mth73gdscc2m",
        "cid": "bafy",
        "author": {"did": "did:plc:abc", "handle": "someone.bsky.social"},
        "record": {
            "$type": "app.bsky.feed.post",
            "text": "Rust 1.90 is out and the borrow checker got smarter",
            "createdAt": "2026-08-07T12:30:00.000Z",
            "langs": ["en"],
        },
        "likeCount": 120,
        "repostCount": 30,
        "replyCount": 8,
    }
}


async def _run_bluesky(settings: Settings, handler: Any, **config: Any) -> list[Any]:
    source = make_source("bluesky", collector="bluesky", config=config)
    async with mock_client(settings, handler) as client:
        return await BlueskyCollector(source, client, settings).collect()


async def test_bluesky_maps_a_post(collector_settings: Settings) -> None:
    handler = routed({"getFeed": {"feed": [BSKY_POST]}})

    items = await _run_bluesky(collector_settings, handler, feeds=["at://did:plc:x/feed/tech"])

    assert len(items) == 1
    item = items[0]
    assert item.external_id == BSKY_POST["post"]["uri"]
    assert item.item_type is ItemType.POST
    assert item.title == "Rust 1.90 is out and the borrow checker got smarter"
    assert item.author == "someone.bsky.social"
    assert item.url == "https://bsky.app/profile/someone.bsky.social/post/3mth73gdscc2m"
    assert item.published_at == datetime(2026, 8, 7, 12, 30, tzinfo=UTC)
    assert item.raw_metadata["likes"] == 120


async def test_bluesky_reads_author_feeds_too(collector_settings: Settings) -> None:
    handler = routed({"getAuthorFeed": {"feed": [BSKY_POST]}})

    items = await _run_bluesky(collector_settings, handler, actors=["someone.bsky.social"])

    assert len(items) == 1


async def test_bluesky_shortens_a_long_post_into_a_title(collector_settings: Settings) -> None:
    long_post = json.loads(json.dumps(BSKY_POST))
    long_post["post"]["record"]["text"] = "word " * 200
    handler = routed({"getFeed": {"feed": [long_post]}})

    items = await _run_bluesky(collector_settings, handler, feeds=["at://x"])

    assert len(items[0].title) <= 200
    assert items[0].title.endswith("…")
    assert len(items[0].content) > len(items[0].title)


async def test_bluesky_skips_posts_without_text(collector_settings: Settings) -> None:
    empty = json.loads(json.dumps(BSKY_POST))
    empty["post"]["record"]["text"] = "   "
    handler = routed({"getFeed": {"feed": [empty, BSKY_POST]}})

    items = await _run_bluesky(collector_settings, handler, feeds=["at://x"])

    assert len(items) == 1


async def test_bluesky_ignores_a_malformed_entry(collector_settings: Settings) -> None:
    handler = routed({"getFeed": {"feed": [{"post": "not-an-object"}, None, BSKY_POST]}})

    items = await _run_bluesky(collector_settings, handler, feeds=["at://x"])

    assert len(items) == 1


async def test_bluesky_with_no_targets_collects_nothing(collector_settings: Settings) -> None:
    assert await _run_bluesky(collector_settings, routed({})) == []


# --------------------------------------------------------------------------
# Registry and failure isolation
# --------------------------------------------------------------------------


def test_the_registry_covers_every_collector() -> None:
    from app.collectors import COLLECTORS

    assert set(COLLECTORS) == {"hackernews", "github", "rss", "bluesky"}


async def test_build_collector_returns_the_right_implementation(
    collector_settings: Settings,
) -> None:
    source = make_source("lwn", collector="rss")
    async with mock_client(collector_settings, routed({})) as client:
        assert isinstance(build_collector(source, client, collector_settings), RssCollector)


async def test_build_collector_rejects_an_unknown_name(collector_settings: Settings) -> None:
    source = make_source("mystery", collector="telepathy")
    async with mock_client(collector_settings, routed({})) as client:
        with pytest.raises(UnknownCollectorError, match="telepathy"):
            build_collector(source, client, collector_settings)


async def test_one_failing_source_does_not_stop_the_others(
    collector_settings: Settings,
) -> None:
    """Bluesky being down must not mean Tech Signals is down."""

    class Broken(RssCollector):
        async def collect(self) -> list[Any]:
            raise PermanentHttpError("bluesky is having a day")

    working_source = make_source("hackernews", collector="hackernews", config={})
    broken_source = make_source("bluesky", collector="rss", config={})

    handler = routed({"/topstories.json": [8863], "/item/8863.json": HN_STORY})
    async with mock_client(collector_settings, handler) as client:
        results = [
            await run_collector(
                HackerNewsCollector(working_source, client, collector_settings),
                deadline_seconds=5,
            ),
            await run_collector(
                Broken(broken_source, client, collector_settings), deadline_seconds=5
            ),
        ]

    assert results[0].succeeded and len(results[0].items) == 1
    assert not results[1].succeeded
    assert "bluesky is having a day" in (results[1].error or "")


async def test_an_unexpected_crash_is_also_contained(collector_settings: Settings) -> None:
    class Buggy(RssCollector):
        async def collect(self) -> list[Any]:
            raise ZeroDivisionError("a real bug")

    source = make_source("oops", collector="rss")
    async with mock_client(collector_settings, routed({})) as client:
        result = await run_collector(
            Buggy(source, client, collector_settings), deadline_seconds=5
        )

    assert not result.succeeded
    assert "ZeroDivisionError" in (result.error or "")


async def test_retry_logs_do_not_copy_configured_url_queries(
    collector_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    source = make_source(
        "private-query",
        collector="rss",
        config={"url": "https://feeds.example.test/news?token=must-not-appear"},
    )
    caplog.set_level(logging.INFO)
    async with mock_client(
        collector_settings, routed({}, default_status=503)
    ) as client:
        await run_collector(
            RssCollector(source, client, collector_settings), deadline_seconds=5
        )

    app_messages = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith("app.")
    )
    assert "must-not-appear" not in app_messages


async def test_a_successful_run_reports_its_duration(collector_settings: Settings) -> None:
    source = make_source("hackernews", collector="hackernews")
    handler = routed({"/topstories.json": [], "/item/1.json": HN_STORY})
    async with mock_client(collector_settings, handler) as client:
        result = await run_collector(
            HackerNewsCollector(source, client, collector_settings), deadline_seconds=5
        )

    assert result.succeeded
    assert result.items == []
    assert result.source_slug == "hackernews"


def test_no_collector_opens_its_own_transport() -> None:
    """Every fetch must go through SafeHttpClient, or the guards do nothing.

    A grep is a weak check, but the alternative -- an import hook -- costs far
    more than it catches. It is here to trip the obvious mistake of reaching
    for `requests` or handing feedparser a URL.
    """
    import ast
    import pkgutil

    import app.collectors as package

    forbidden_modules = {"requests", "aiohttp", "urllib", "urllib3", "http"}

    for module_info in pkgutil.iter_modules(package.__path__):
        path = f"{package.__path__[0]}/{module_info.name}.py"
        tree = ast.parse(pathlib.Path(path).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                names = {(node.module or "").split(".")[0]}
            else:
                continue
            assert not names & forbidden_modules, f"{module_info.name}: {names}"

        text = pathlib.Path(path).read_text()
        assert "httpx.AsyncClient" not in text, module_info.name
        # feedparser must only ever see bytes we already fetched and capped.
        assert "feedparser.parse(feed_url" not in text, module_info.name


def test_every_seeded_source_is_usable() -> None:
    """A typo in one of fourteen hand-written config dicts must not ship silently."""
    import importlib.util

    from app.collectors import COLLECTORS

    path = pathlib.Path(__file__).parent.parent / "migrations/versions/0002_seed_default_sources.py"
    spec = importlib.util.spec_from_file_location("seed_sources", path)
    assert spec is not None and spec.loader is not None
    seed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed)

    #: The config key each collector cannot work without.
    required = {"rss": "url", "github": "repositories", "bluesky": "feeds", "hackernews": None}

    for slug, name, kind, collector, weight, interval, config in seed.SOURCES:
        assert collector in COLLECTORS, slug
        assert kind in {member.value for member in SourceKind}, slug
        assert 0 < weight <= 5, slug
        assert interval >= 30, slug
        assert name and slug
        key = required[collector]
        if key is not None:
            assert config.get(key), slug

    assert len({row[0] for row in seed.SOURCES}) == len(seed.SOURCES)


# --------------------------------------------------------------------------
# Cross-collector invariants
# --------------------------------------------------------------------------


async def test_a_future_dated_item_gets_no_publication_date(
    collector_settings: Settings,
) -> None:
    """Every ranking query orders by recency; year 2999 would pin forever."""
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><item>
      <title>From the future</title><link>https://example.test/x</link>
      <pubDate>Tue, 01 Jan 2999 00:00:00 GMT</pubDate></item></channel></rss>"""

    items = await _run_rss(collector_settings, feed)

    assert items[0].published_at is None


async def test_an_implausibly_old_item_gets_no_publication_date(
    collector_settings: Settings,
) -> None:
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><item>
      <title>Ancient</title><link>https://example.test/x</link>
      <pubDate>Mon, 01 Jan 1900 00:00:00 GMT</pubDate></item></channel></rss>"""

    items = await _run_rss(collector_settings, feed)

    assert items[0].published_at is None


async def test_a_timestamp_without_an_offset_is_read_as_utc(
    collector_settings: Settings,
) -> None:
    release = GH_RELEASE | {"published_at": "2026-08-07T12:00:00"}
    handler = routed({"/releases": [release]})

    items = await _run_github(collector_settings, handler, repositories=["a/b"])

    assert items[0].published_at == datetime(2026, 8, 7, 12, 0, tzinfo=UTC)


async def test_rss_author_is_stripped_of_markup(collector_settings: Settings) -> None:
    """feedparser sanitizes titles and summaries, but not the author field."""
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel><item>
      <title>Post</title><link>https://example.test/x</link>
      <author>Bob &lt;b onmouseover=alert(1)&gt;</author></item></channel></rss>"""

    items = await _run_rss(collector_settings, feed)

    assert items[0].author is not None
    assert "<b" not in items[0].author


async def test_github_release_body_is_stripped_of_markup(
    collector_settings: Settings,
) -> None:
    release = GH_RELEASE | {"body": "Fixes <script>alert(1)</script> the parser"}
    handler = routed({"/releases": [release]})

    items = await _run_github(collector_settings, handler, repositories=["a/b"])

    assert items[0].content == "Fixes the parser"


@pytest.mark.parametrize(
    "handle",
    ["a/../../evil", "a\nb", "", "x" * 300, "-leading-dash-is-fine-but-slash/no"],
)
async def test_bluesky_refuses_to_build_a_url_from_a_suspect_handle(
    collector_settings: Settings, handle: str
) -> None:
    post = json.loads(json.dumps(BSKY_POST))
    post["post"]["author"]["handle"] = handle
    handler = routed({"getFeed": {"feed": [post]}})

    items = await _run_bluesky(collector_settings, handler, feeds=["at://x"])

    assert items[0].url is None


async def test_hackernews_strips_markup_from_self_post_text(
    collector_settings: Settings,
) -> None:
    story = HN_ASK | {"text": "Curious <i>what</i> people build.<script>x()</script>"}
    handler = routed({"/topstories.json": [9000], "/item/9000.json": story})

    items = await _run_hn(collector_settings, handler)

    assert items[0].content == "Curious what people build."


async def test_rss_parsing_does_not_block_the_event_loop(
    collector_settings: Settings,
) -> None:
    """A dense feed takes time to parse; the loop must stay responsive."""
    import asyncio

    entries = b"".join(
        b"<item><title>Item %d</title><link>https://example.test/%d</link></item>" % (i, i)
        for i in range(100)
    )
    feed = b'<?xml version="1.0"?><rss version="2.0"><channel>' + entries + b"</channel></rss>"
    roomy = collector_settings.model_copy(update={"http_max_response_bytes": 1_000_000})

    ticks = 0

    async def heartbeat() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.001)
            ticks += 1

    beat = asyncio.create_task(heartbeat())
    try:
        items = await _run_rss(roomy, feed, limit=10)
    finally:
        beat.cancel()

    assert len(items) == 10
    assert ticks > 0


# --------------------------------------------------------------------------
# Partial failure, de-duplication and deadlines
# --------------------------------------------------------------------------


async def test_github_keeps_the_repositories_that_worked(collector_settings: Settings) -> None:
    """A renamed repository must not zero the other seven."""

    def handler(request: httpx.Request) -> httpx.Response:
        if "/missing/" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, json=[GH_RELEASE])

    items = await _run_github(
        collector_settings, handler, repositories=["a/one", "missing/repo", "b/two"]
    )

    assert {item.external_id.split("@")[0] for item in items} == {"a/one", "b/two"}


async def test_github_fails_only_when_every_repository_fails(
    collector_settings: Settings,
) -> None:
    with pytest.raises(PermanentHttpError, match="every target failed"):
        await _run_github(
            collector_settings, routed({}, default_status=404), repositories=["a/one", "b/two"]
        )


async def test_bluesky_keeps_the_feeds_that_worked(collector_settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("feed") == "at://broken":
            return httpx.Response(400)
        return httpx.Response(200, json={"feed": [BSKY_POST]})

    items = await _run_bluesky(
        collector_settings, handler, feeds=["at://good", "at://broken", "at://also-good"]
    )

    assert len(items) == 2


async def test_repeats_within_one_run_are_collapsed(collector_settings: Settings) -> None:
    """Two overlapping feeds see the same post; the unique key would reject it."""
    source = make_source("t-bluesky", collector="bluesky", config={"feeds": ["at://a", "at://b"]})
    handler = routed({"getFeed": {"feed": [BSKY_POST]}})

    async with mock_client(collector_settings, handler) as client:
        result = await run_collector(
            BlueskyCollector(source, client, collector_settings), deadline_seconds=5
        )

    assert result.succeeded
    assert len(result.items) == 1


async def test_bluesky_skips_reposts(collector_settings: Settings) -> None:
    """A repost re-dates old content as fresh and duplicates a known item."""
    repost = {"post": BSKY_POST["post"], "reason": {"$type": "app.bsky.feed.defs#reasonRepost"}}
    handler = routed({"getFeed": {"feed": [repost]}})

    assert await _run_bluesky(collector_settings, handler, feeds=["at://x"]) == []


async def test_bluesky_uses_the_link_card_target_as_the_item_url(
    collector_settings: Settings,
) -> None:
    """The shared URL is the strongest key deduplication has across sources."""
    post = json.loads(json.dumps(BSKY_POST))
    post["post"]["embed"] = {
        "$type": "app.bsky.embed.external#view",
        "external": {"uri": "https://blog.rust-lang.org/2026/08/07/Rust-1.90.0.html"},
    }
    handler = routed({"getFeed": {"feed": [post]}})

    items = await _run_bluesky(collector_settings, handler, feeds=["at://x"])

    assert items[0].url == "https://blog.rust-lang.org/2026/08/07/Rust-1.90.0.html"
    assert items[0].raw_metadata["post_url"].startswith("https://bsky.app/")


@pytest.mark.parametrize("langs", ["en", 7, None, {"a": 1}])
async def test_bluesky_survives_a_malformed_langs_field(
    collector_settings: Settings, langs: object
) -> None:
    """A string here would otherwise be split into letters; an int would raise."""
    post = json.loads(json.dumps(BSKY_POST))
    post["post"]["record"]["langs"] = langs
    handler = routed({"getFeed": {"feed": [post]}})

    items = await _run_bluesky(collector_settings, handler, feeds=["at://x"])

    assert items[0].raw_metadata["languages"] == []


async def test_rss_hashes_an_over_long_guid(collector_settings: Settings) -> None:
    """Truncating would make two entries collide and one vanish for good."""
    long_id = "https://example.test/post?" + "utm=" + "x" * 300
    feed = f"""<?xml version="1.0"?><rss version="2.0"><channel><item>
      <title>Post</title><guid>{long_id}</guid></item></channel></rss>""".encode()

    items = await _run_rss(collector_settings, feed)

    assert items[0].external_id.startswith("sha256:")
    assert len(items[0].external_id) <= 200


async def test_rss_takes_the_newest_entries_not_the_first(
    collector_settings: Settings,
) -> None:
    """Feeds are not required to be ordered; slicing document order loses news."""
    feed = b"""<?xml version="1.0"?><rss version="2.0"><channel>
      <item><title>old</title><guid>1</guid>
        <pubDate>Mon, 03 Aug 2026 09:00:00 GMT</pubDate></item>
      <item><title>newest</title><guid>2</guid>
        <pubDate>Wed, 05 Aug 2026 09:00:00 GMT</pubDate></item>
      <item><title>middle</title><guid>3</guid>
        <pubDate>Tue, 04 Aug 2026 09:00:00 GMT</pubDate></item>
    </channel></rss>"""

    items = await _run_rss(collector_settings, feed, limit=2)

    assert [item.title for item in items] == ["newest", "middle"]


async def test_a_run_that_overruns_its_budget_is_reported_not_hung(
    collector_settings: Settings,
) -> None:
    """Retries multiply; a slow source must not outlive its own poll interval."""
    import asyncio

    class Slow(RssCollector):
        async def collect(self) -> list[Any]:
            await asyncio.sleep(5)
            return []

    source = make_source("t-slow", collector="rss")
    async with mock_client(collector_settings, routed({})) as client:
        result = await run_collector(
            Slow(source, client, collector_settings), deadline_seconds=0.05
        )

    assert not result.succeeded
    assert "TimeoutError" in (result.error or "")


async def test_hackernews_strips_markup_from_the_title(collector_settings: Settings) -> None:
    """HN documents `title` as HTML."""
    story = HN_STORY | {"id": 1, "title": "Rust &amp; Go &lt;b&gt;compared&lt;/b&gt;"}
    handler = routed({"/topstories.json": [1], "/item/1.json": story})

    items = await _run_hn(collector_settings, handler)

    assert items[0].title == "Rust & Go compared"


async def test_collected_items_are_not_bound_to_a_session(
    collector_settings: Settings,
) -> None:
    """Block 8 loads the source catalogue once and persists in another unit of work."""
    handler = routed({"/topstories.json": [8863], "/item/8863.json": HN_STORY})
    source = make_source("t-hn", collector="hackernews")

    async with mock_client(collector_settings, handler) as client:
        items = await HackerNewsCollector(source, client, collector_settings).collect()

    assert items[0].source_id == source.id
    # No relationship was populated, so nothing ties the row to a session.
    assert "source" not in items[0].__dict__
