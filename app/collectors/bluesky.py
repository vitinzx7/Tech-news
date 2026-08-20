"""Bluesky, through the unauthenticated public AppView.

Only endpoints that answer without credentials are used:

* ``app.bsky.feed.getFeed``       -- a feed generator's output (a topical feed)
* ``app.bsky.feed.getAuthorFeed`` -- one account's posts

``app.bsky.feed.searchPosts`` is deliberately absent: the public AppView
answers it with 403 unless the caller is authenticated, and this project must
work with no credentials at all. The Jetstream firehose is also out of scope
for now -- it is a WebSocket stream, so it needs a different runtime shape
than polling, and the ``Collector`` interface is what the rest of the system
depends on, not the transport. Adding either later means adding a class here
and nothing else.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from app.collectors.base import (
    Collector,
    http_url_or_none,
    non_negative_int,
    parse_iso_timestamp,
)
from app.core.text import collapse_whitespace, first_line
from app.domain.enums import ItemType
from app.domain.models import RawItem

logger = logging.getLogger(__name__)

API_ROOT = "https://public.api.bsky.app/xrpc"
POST_URL = "https://bsky.app/profile/{handle}/post/{rkey}"

DEFAULT_LIMIT = 50
MAX_LIMIT = 100
#: Posts have no title; this much of the text stands in for one.
TITLE_PREVIEW_LENGTH = 200
#: The handle comes from the remote payload and is interpolated into a URL we
#: store and later publish, so it is validated rather than trusted.
HANDLE_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}$")
RKEY_PATTERN = re.compile(r"^[a-zA-Z0-9.\-_~]{1,128}$")


class BlueskyCollector(Collector):
    name = "bluesky"

    async def collect(self) -> list[RawItem]:
        limit = self.config_int("limit", DEFAULT_LIMIT, maximum=MAX_LIMIT)
        feeds = self.config_list("feeds")
        actors = self.config_list("actors")
        if not feeds and not actors:
            logger.warning("bluesky_source_has_no_targets", extra={"source": self.source.slug})
            return []

        # Prefixed so one call can iterate both kinds, and so a failing feed
        # costs only that feed. Targets that fail are logged and skipped.
        targets = [f"feed:{feed}" for feed in feeds] + [f"actor:{actor}" for actor in actors]

        async def fetch(target: str) -> list[RawItem]:
            kind, _, value = target.partition(":")
            if kind == "feed":
                return await self._collect(
                    f"{API_ROOT}/app.bsky.feed.getFeed", {"feed": value, "limit": limit}
                )
            return await self._collect(
                f"{API_ROOT}/app.bsky.feed.getAuthorFeed",
                {"actor": value, "limit": limit, "filter": "posts_no_replies"},
            )

        return await self.collect_targets(targets, fetch)

    async def _collect(self, url: str, params: dict[str, object]) -> list[RawItem]:
        payload = await self.fetch_json(url, params=params)
        if not isinstance(payload, dict):
            logger.warning("bluesky_response_not_an_object", extra={"source": self.source.slug})
            return []
        feed = payload.get("feed")
        if not isinstance(feed, list):
            return []

        items = []
        for entry in feed:
            if not isinstance(entry, dict):
                continue
            # A repost carries the original post with the original's
            # timestamp: ingesting it would re-date old content as fresh and
            # duplicate an item this source has already reported.
            if isinstance(entry.get("reason"), dict):
                continue
            item = self._to_raw_item(entry.get("post"))
            if item is not None:
                items.append(item)
        return items

    def _to_raw_item(self, post: Any) -> RawItem | None:
        if not isinstance(post, dict):
            return None
        uri = post.get("uri")
        record = post.get("record")
        author = post.get("author")
        if not isinstance(uri, str) or not isinstance(record, dict):
            return None

        text = record.get("text")
        if not isinstance(text, str) or not text.strip():
            return None
        text = collapse_whitespace(text)

        handle = author.get("handle") if isinstance(author, dict) else None
        post_url = _post_url(uri, handle)
        # A post that links out is *about* that link. Storing the link as the
        # item's URL is what lets deduplication match this post against the
        # blog entry and the Hacker News submission of the same thing; the
        # permalink is kept alongside so the API can still point at the post.
        linked_url = _embedded_link(post.get("embed"))

        return RawItem(
            source_id=self.source.id,
            external_id=uri,
            item_type=ItemType.POST,
            title=first_line(text, TITLE_PREVIEW_LENGTH),
            content=text,
            author=handle if isinstance(handle, str) else None,
            url=linked_url or post_url,
            published_at=parse_iso_timestamp(record.get("createdAt")),
            raw_metadata={
                "likes": non_negative_int(post.get("likeCount")),
                "shares": non_negative_int(post.get("repostCount")),
                "comments": non_negative_int(post.get("replyCount")),
                "languages": _languages(record.get("langs")),
                "post_url": post_url,
            },
        )


def _post_url(uri: str, handle: str | None) -> str | None:
    """Turn an ``at://`` URI into the web address a reader can open."""
    if not handle or not HANDLE_PATTERN.match(handle):
        return None
    rkey = uri.rsplit("/", 1)[-1]
    if not RKEY_PATTERN.match(rkey):
        return None
    return POST_URL.format(handle=handle, rkey=rkey)


def _embedded_link(embed: object) -> str | None:
    """The target of a link card, when the post has one."""
    if not isinstance(embed, dict):
        return None
    external = embed.get("external")
    if isinstance(external, dict):
        return http_url_or_none(external.get("uri"))
    # A quote post with a link card nests one level deeper.
    media = embed.get("media")
    if isinstance(media, dict) and isinstance(media.get("external"), dict):
        return http_url_or_none(media["external"].get("uri"))
    return None


def _languages(value: object) -> list[str]:
    """A string here instead of a list would otherwise be split into letters."""
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, str)][:5]
