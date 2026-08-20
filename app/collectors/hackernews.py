"""Hacker News, via the official public Firebase API.

https://github.com/HackerNews/API -- no key, no quota documented, but every
story is a separate request, so a run is bounded by ``limit`` and by a
semaphore rather than by the size of the front page.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.collectors.base import (
    Collector,
    http_url_or_none,
    non_negative_int,
    utc_from_epoch,
)
from app.core.text import first_line, strip_html
from app.domain.enums import ItemType
from app.domain.limits import MAX_TITLE_LENGTH
from app.domain.models import RawItem

logger = logging.getLogger(__name__)

API_ROOT = "https://hacker-news.firebaseio.com/v0"
ITEM_PAGE = "https://news.ycombinator.com/item?id="

#: Which ranking to read. "top" is the front page; "new" is the firehose,
#: which is noisier but catches things before they are voted up.
LISTINGS = {
    "top": f"{API_ROOT}/topstories.json",
    "new": f"{API_ROOT}/newstories.json",
    "best": f"{API_ROOT}/beststories.json",
}
DEFAULT_LIMIT = 60
MAX_LIMIT = 200


class HackerNewsCollector(Collector):
    name = "hackernews"

    async def collect(self) -> list[RawItem]:
        listing = self.config_str("listing", "top") or "top"
        if listing not in LISTINGS:
            logger.warning(
                "hackernews_unknown_listing",
                extra={"source": self.source.slug, "listing": listing[:40]},
            )
            listing = "top"
        url = LISTINGS[listing]
        limit = self.config_int("limit", DEFAULT_LIMIT, maximum=MAX_LIMIT)

        payload = await self.fetch_json(url)
        if not isinstance(payload, list):
            logger.warning("hackernews_listing_not_a_list", extra={"source": self.source.slug})
            return []
        story_ids = [entry for entry in payload[:limit] if isinstance(entry, int)]

        semaphore = asyncio.Semaphore(self.settings.collector_max_concurrency)

        async def fetch_story(story_id: int) -> dict[str, Any] | None:
            async with semaphore:
                story = await self.fetch_json(f"{API_ROOT}/item/{story_id}.json")
            return story if isinstance(story, dict) else None

        # A single dead story id must not lose the other 59: gather the
        # exceptions instead of letting the first one cancel the group.
        results = await asyncio.gather(
            *(fetch_story(story_id) for story_id in story_ids), return_exceptions=True
        )

        items: list[RawItem] = []
        failures = 0
        for story in results:
            if isinstance(story, asyncio.CancelledError):
                # `return_exceptions=True` turns cancellation into a value.
                # Swallowing it would make shutdown and per-source deadlines
                # silently ineffective.
                raise story
            if isinstance(story, BaseException):
                failures += 1
                continue
            item = self._to_raw_item(story)
            if item is not None:
                items.append(item)

        if failures:
            logger.info(
                "hackernews_partial_fetch",
                extra={"source": self.source.slug, "failed": failures, "requested": len(story_ids)},
            )
        return items

    def _to_raw_item(self, story: dict[str, Any] | None) -> RawItem | None:
        if not story or story.get("deleted") or story.get("dead"):
            return None
        story_id = story.get("id")
        title = story.get("title")
        if not isinstance(story_id, int) or not isinstance(title, str):
            return None

        url = http_url_or_none(story.get("url"))
        if url is None:
            # "Ask HN" and "Show HN" posts have no external link; the
            # discussion itself is the artefact.
            url = f"{ITEM_PAGE}{story_id}"
            item_type = ItemType.DISCUSSION
        else:
            item_type = ItemType.ARTICLE

        author = story.get("by")
        return RawItem(
            source_id=self.source.id,
            external_id=str(story_id),
            item_type=item_type,
            # HN documents `title` as HTML, so it goes through the same
            # stripper as everything else even though it is usually plain.
            title=first_line(strip_html(title), MAX_TITLE_LENGTH),
            content=strip_html(story.get("text")) if isinstance(story.get("text"), str) else None,
            author=author if isinstance(author, str) else None,
            url=url,
            published_at=utc_from_epoch(story.get("time")),
            raw_metadata={
                "score": non_negative_int(story.get("score")),
                "descendants": non_negative_int(story.get("descendants")),
                "hn_type": story.get("type"),
                "discussion_url": f"{ITEM_PAGE}{story_id}",
            },
        )
