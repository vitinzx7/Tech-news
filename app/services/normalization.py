"""Turning a raw item into the canonical form the rest of the system queries.

Collectors already guarantee plain text and a plausible timestamp; this stage
adds what *comparison* needs and the source could not provide:

* a canonical URL and its digest, so "same page" becomes an index lookup
  instead of a string guess;
* a fingerprint and a token set, so "same headline" survives rewording;
* engagement counters under one set of names, whatever the source called them;
* a publication time that is never null, so no downstream query has to branch.

It is a pure function of a stored ``RawItem``. That matters: when the cleaning
rules improve, every raw row can be re-normalized without touching the
network, which is the whole reason the two tables are separate.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.core.text import first_line, strip_html
from app.core.urls import canonicalize_url, host_of, url_digest
from app.domain.limits import MAX_TITLE_LENGTH
from app.domain.models import NormalizedItem, RawItem
from app.services.tokenization import fingerprint, tokenize

#: Engagement counters, under the names every collector agrees to use.
METRIC_FIELDS = ("likes", "comments", "shares", "score")


def normalize(raw_item: RawItem) -> NormalizedItem | None:
    """Build the normalized form of ``raw_item``, or ``None`` if it is unusable.

    An item with no readable headline is dropped rather than stored with a
    placeholder: it can never match anything, so it would only ever be noise
    in the candidate queries.
    """
    title = first_line(strip_html(raw_item.title), MAX_TITLE_LENGTH)
    if not title:
        return None

    canonical_url = canonicalize_url(raw_item.url)
    metrics = _metrics(raw_item.raw_metadata)

    return NormalizedItem(
        raw_item_id=raw_item.id,
        source_id=raw_item.source_id,
        item_type=raw_item.item_type,
        title=title,
        title_fingerprint=fingerprint(title),
        title_tokens=tokenize(title),
        content=strip_html(raw_item.content),
        author=strip_html(raw_item.author),
        url=canonical_url,
        url_hash=url_digest(canonical_url),
        domain=host_of(canonical_url),
        published_at=_published_at(raw_item),
        **metrics,
    )


def _published_at(raw_item: RawItem) -> datetime:
    """When this item entered the world, as well as we can tell.

    Falling back to the collection time keeps the column non-null, which keeps
    every recency calculation free of null handling. It is also the honest
    estimate: an item we first saw at 14:00 is at most as old as that.
    """
    return raw_item.published_at or raw_item.collected_at or datetime.now(tz=UTC)


def _metrics(raw_metadata: dict[str, Any]) -> dict[str, int | None]:
    """Read the shared counter names, ignoring anything that is not a count.

    ``None`` and ``0`` mean different things here: a source that does not
    report likes at all must not look like a post nobody liked.
    """
    metrics: dict[str, int | None] = {}
    for field in METRIC_FIELDS:
        value = raw_metadata.get(field)
        usable = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        metrics[field] = value if usable else None
    return metrics
