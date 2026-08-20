"""A generic RSS/Atom collector.

Feeds are configuration, not code: adding LWN or the Go blog is a row in
``sources``, and nothing here knows about any particular site.

The one rule that matters: **feedparser is only ever handed bytes.** Given a
URL or a path it does its own I/O -- following redirects with no timeout,
reading without a size limit, and accepting ``file://`` and bare filesystem
paths, which makes ``feedparser.parse(url)`` simultaneously an SSRF primitive,
a local-file read and an out-of-memory lever. Fetching through
``SafeHttpClient`` first removes all of that.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import UTC, datetime
from typing import Any

import feedparser

from app.collectors.base import Collector, http_url_or_none, sanitize_published_at
from app.core.text import first_line, strip_html
from app.domain.enums import ItemType
from app.domain.limits import MAX_AUTHOR_LENGTH, MAX_EXTERNAL_ID_LENGTH, MAX_TITLE_LENGTH
from app.domain.models import RawItem

logger = logging.getLogger(__name__)

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
#: Sort position for entries a feed dates not at all.
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class RssCollector(Collector):
    name = "rss"

    async def collect(self) -> list[RawItem]:
        feed_url = self.config_str("url")
        if not feed_url:
            logger.warning("rss_source_has_no_url", extra={"source": self.source.slug})
            return []
        limit = self.config_int("limit", DEFAULT_LIMIT, maximum=MAX_LIMIT)

        payload = await self.fetch_bytes(feed_url)
        # feedparser is synchronous and CPU-bound. The densest feed that still
        # fits the fetch size cap holds ~100k entries and takes seconds to
        # parse; doing that inline would stall the API, the SSE stream and the
        # health check for the whole duration.
        parsed = await asyncio.to_thread(feedparser.parse, payload)

        if parsed.bozo and not parsed.entries:
            # A feed that is both malformed and empty told us nothing; one
            # that is malformed but parsed partially is still worth reading.
            logger.warning(
                "rss_feed_unparseable",
                extra={
                    "source": self.source.slug,
                    "error": str(parsed.get("bozo_exception"))[:200],
                },
            )
            return []

        # Newest first, then truncate: feeds are not required to be ordered,
        # and slicing document order would drop exactly the recent entries
        # this system exists to notice.
        entries = sorted(parsed.entries, key=_sort_key, reverse=True)[:limit]

        items = []
        for entry in entries:
            item = self._to_raw_item(entry, feed_url)
            if item is not None:
                items.append(item)
        return items

    def _to_raw_item(self, entry: Any, feed_url: str) -> RawItem | None:
        title = first_line(strip_html(_text(entry, "title")), MAX_TITLE_LENGTH)
        link = _text(entry, "link")
        if not title and not link:
            return None

        content = strip_html(_entry_content(entry))
        return RawItem(
            source_id=self.source.id,
            external_id=_external_id(entry, feed_url, title, link),
            item_type=ItemType.ARTICLE,
            title=title,
            content=content,
            # feedparser sanitizes titles and summaries but not authors.
            author=first_line(strip_html(_text(entry, "author")), MAX_AUTHOR_LENGTH),
            url=http_url_or_none(link),
            published_at=_entry_timestamp(entry),
            raw_metadata={
                "feed_url": feed_url,
                "tags": _tags(entry),
            },
        )


def _text(entry: Any, key: str) -> str | None:
    value = entry.get(key)
    return value if isinstance(value, str) and value.strip() else None


def _entry_content(entry: Any) -> str | None:
    """Prefer the full content element, fall back to the summary."""
    contents = entry.get("content")
    if isinstance(contents, list) and contents:
        value = contents[0].get("value") if isinstance(contents[0], dict) else None
        if isinstance(value, str):
            return value
    return _text(entry, "summary")


def _sort_key(entry: Any) -> datetime:
    return _entry_timestamp(entry) or EPOCH


def _entry_timestamp(entry: Any) -> datetime | None:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed = entry.get(key)
        if parsed is None:
            continue
        try:
            return sanitize_published_at(datetime(*parsed[:6]).replace(tzinfo=UTC))
        except (TypeError, ValueError):
            continue
    return None


def _tags(entry: Any) -> list[str]:
    tags = entry.get("tags")
    if not isinstance(tags, list):
        return []
    terms = []
    for tag in tags[:20]:
        term = tag.get("term") if isinstance(tag, dict) else None
        if isinstance(term, str) and term.strip():
            terms.append(term.strip()[:60])
    return terms


def _external_id(entry: Any, feed_url: str, title: str | None, link: str | None) -> str:
    """A stable identity for the entry.

    Feeds are inconsistent: some publish a proper ``<guid>``, some only a
    link, some neither. Falling back to a digest of the feed URL plus title
    keeps re-polling idempotent instead of producing a fresh row every cycle.
    """
    for candidate in (entry.get("id"), link):
        if isinstance(candidate, str) and candidate.strip():
            value = candidate.strip()
            # A GUID longer than the column would be truncated, and two
            # permalinks differing only in a tracking parameter would then
            # collapse into one -- making an entry disappear for good.
            if len(value) > MAX_EXTERNAL_ID_LENGTH:
                return _digest(value)
            return value
    return _digest(f"{feed_url}\n{title or ''}")


def _digest(value: str) -> str:
    return f"sha256:{hashlib.sha256(value.encode()).hexdigest()}"
