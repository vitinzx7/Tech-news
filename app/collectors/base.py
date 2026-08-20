"""The collector contract and the failure isolation around it.

Every polled source -- JSON API, XML feed, public AppView -- is reduced to the
same shape: ``collect()`` returns the :class:`RawItem` rows that source
currently offers. Rows are built but not persisted, and reference their source
by id rather than by object, which is what lets every collector be tested
without a database and keeps the result independent of any session.

The shape is deliberately *pull*. A push-shaped source (the Bluesky Jetstream
firehose) does not fit it: it is unbounded and delivers continuously, so it
would need a background task buffering into a queue that a thin ``collect()``
drains, or a second method returning an ``AsyncIterator``. That seam does not
exist yet, and pretending a firehose is "just another subclass" would be
untrue -- what the interface does guarantee is that the rest of the system
depends on ``RawItem``, not on any source's transport.
"""

from __future__ import annotations

import abc
import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from app.core.config import Settings
from app.core.http import HttpError, PermanentHttpError, RateLimitedError, SafeHttpClient
from app.core.retry import with_retries
from app.domain.limits import is_http_url
from app.domain.models import RawItem, Source

T = TypeVar("T")

logger = logging.getLogger(__name__)

#: How far ahead of now a source may claim something was published. Every
#: ranking query in the system orders by recency, so an item dated 2999 would
#: pin itself to the top of every list forever. A little slack absorbs clock
#: skew between us and the source.
MAX_FUTURE_SKEW = timedelta(hours=1)
#: Anything older than this is a parsing accident, not a publication date.
EARLIEST_PLAUSIBLE = datetime(1995, 1, 1, tzinfo=UTC)


@dataclass(slots=True)
class CollectionResult:
    """What one collector run produced, successfully or not."""

    source_slug: str
    items: list[RawItem] = field(default_factory=list)
    error: str | None = None
    error_type: str | None = None
    retry_after_seconds: float | None = None
    duration_seconds: float = 0.0

    @property
    def succeeded(self) -> bool:
        return self.error is None


class Collector(abc.ABC):
    """Base class for every source integration.

    Subclasses implement :meth:`collect`. Transport concerns -- timeouts,
    redirect validation, response size, retries -- belong to
    :class:`~app.core.http.SafeHttpClient` and :func:`fetch_json`, never to a
    subclass, so a new collector cannot forget them.

    Two invariants every subclass must uphold, because everything downstream
    assumes them:

    * all text on a returned :class:`RawItem` is **plain text** -- run
      anything that might carry markup through
      :func:`~app.core.text.strip_html`;
    * ``published_at`` is an aware UTC datetime within a plausible range --
      use :func:`sanitize_published_at` or the parsers built on it;
    * ``raw_metadata`` holds a handful of explicitly chosen keys, never the
      whole upstream payload, whose size no source bounds for us. Engagement
      counters use the shared names ``likes``, ``comments``, ``shares`` and
      ``score``, so normalization reads them without a per-source mapping;
      anything else is source-specific detail;
    * rows reference their source by ``source_id``, never by assigning the
      ``Source`` object, so the result is not welded to whichever session
      loaded the source.
    """

    #: Value of ``Source.collector`` this class handles.
    name: str

    def __init__(self, source: Source, client: SafeHttpClient, settings: Settings) -> None:
        self.source = source
        self.client = client
        self.settings = settings

    @abc.abstractmethod
    async def collect(self) -> list[RawItem]:
        """Return the items this source currently offers."""

    def deduplicate(self, items: list[RawItem]) -> list[RawItem]:
        """Collapse repeats within a single run, keeping the first occurrence.

        ``raw_items`` is unique on ``(source_id, external_id)``, and a source
        that reads two overlapping feeds naturally sees the same post twice.
        Collapsing here means the persistence layer never has to reason about
        a conflict the collector could have avoided.
        """
        seen: dict[str, RawItem] = {}
        for item in items:
            seen.setdefault(item.external_id, item)
        if len(seen) != len(items):
            logger.info(
                "collector_dropped_repeats",
                extra={
                    "source": self.source.slug,
                    "collector": self.name,
                    "dropped": len(items) - len(seen),
                },
            )
        return list(seen.values())

    async def fetch_json(
        self,
        url: str,
        *,
        params: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> object:
        """Fetch JSON with the project's retry policy applied."""
        return await self._retrying(
            lambda: self.client.get_json(url, params=params, headers=headers), url
        )

    async def fetch_bytes(
        self,
        url: str,
        *,
        params: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        """Fetch a raw body with the project's retry policy applied."""
        return await self._retrying(
            lambda: self.client.get_bytes(url, params=params, headers=headers), url
        )

    async def _retrying(self, operation: Callable[[], Awaitable[T]], url: str) -> T:
        return await with_retries(
            operation,
            attempts=self.settings.collector_retry_attempts,
            base_delay=self.settings.collector_retry_base_delay,
            max_delay=self.settings.collector_retry_max_delay,
            # Configured feed URLs may carry query values. The transport's
            # own failures already report the host, so never copy the full
            # target into durable retry logs.
            description=f"{self.name}:{self.source.slug}",
        )

    async def collect_targets(
        self, targets: list[str], fetch: Callable[[str], Awaitable[list[RawItem]]]
    ) -> list[RawItem]:
        """Fetch several targets, keeping what succeeds.

        A source that watches eight repositories or two feeds must not lose
        all of them because one was renamed. The whole source only fails when
        every target does.
        """
        items: list[RawItem] = []
        failures: list[str] = []
        for target in targets:
            try:
                items.extend(await fetch(target))
            except HttpError as exc:
                failures.append(target)
                logger.warning(
                    "collector_target_failed",
                    extra={
                        "source": self.source.slug,
                        "collector": self.name,
                        "target": target[:200],
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    },
                )
        if failures and len(failures) == len(targets):
            raise PermanentHttpError(
                f"every target failed for {self.source.slug!r} ({len(failures)} of them)"
            )
        return items

    def config_str(self, key: str, default: str | None = None) -> str | None:
        value = self.source.config.get(key, default)
        return value if isinstance(value, str) else default

    def config_int(self, key: str, default: int, *, maximum: int) -> int:
        """Read a bounded integer from the source configuration.

        Bounded because ``config`` is operator-supplied JSON: a typo of
        ``"limit": 100000`` would otherwise turn one poll into a hundred
        thousand requests.
        """
        value = self.source.config.get(key, default)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            return default
        return min(value, maximum)

    def config_list(self, key: str) -> list[str]:
        value = self.source.config.get(key)
        if not isinstance(value, list):
            return []
        return [entry for entry in value if isinstance(entry, str) and entry]


def non_negative_int(value: object) -> int | None:
    """Coerce an upstream counter, refusing anything that is not a real count."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def http_url_or_none(value: object) -> str | None:
    """Keep a URL only if the database would accept it."""
    return value if isinstance(value, str) and is_http_url(value) else None


def utc_from_epoch(seconds: float | int | None) -> datetime | None:
    """Convert a Unix timestamp to an aware datetime, tolerating junk."""
    if not isinstance(seconds, int | float) or isinstance(seconds, bool):
        return None
    try:
        return sanitize_published_at(datetime.fromtimestamp(float(seconds), tz=UTC))
    except (OverflowError, OSError, ValueError):
        return None


def parse_iso_timestamp(value: object) -> datetime | None:
    """Parse an ISO-8601 string from a remote payload."""
    if not isinstance(value, str):
        return None
    try:
        return sanitize_published_at(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError:
        return None


def sanitize_published_at(value: datetime | None) -> datetime | None:
    """Force UTC awareness and reject dates a source cannot honestly claim.

    Returning ``None`` rather than clamping is deliberate: the normalizer
    already falls back to the collection time, which is a more honest estimate
    of recency than a fabricated timestamp would be.
    """
    if value is None:
        return None
    # A naive value in a `TIMESTAMP WITH TIME ZONE` column would otherwise be
    # interpreted against whatever the session timezone happens to be.
    value = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    now = datetime.now(tz=UTC)
    if value > now + MAX_FUTURE_SKEW or value < EARLIEST_PLAUSIBLE:
        return None
    return value


async def run_collector(
    collector: Collector,
    *,
    deadline_seconds: float,  # not named `timeout`: a policy budget, not a socket option
) -> CollectionResult:
    """Run one collector, converting any failure into a reported result.

    This is the guarantee that Bluesky being down does not stop Hacker News:
    a source failure is data about that source, not an exception that unwinds
    the whole cycle. The deadline matters for the same reason -- retries and
    per-item fetches multiply, and a slow source must not outlive its own poll
    interval and starve every other source behind it.
    """
    started = time.monotonic()
    slug = collector.source.slug
    context = {"source": slug, "collector": collector.name}

    try:
        async with asyncio.timeout(deadline_seconds):
            items = collector.deduplicate(await collector.collect())
    except TimeoutError:
        return _failure(
            slug, context, "TimeoutError", f"exceeded {deadline_seconds}s", started
        )
    except RateLimitedError as exc:
        return _failure(
            slug,
            context,
            type(exc).__name__,
            str(exc),
            started,
            retry_after_seconds=exc.retry_after,
        )
    except HttpError as exc:
        return _failure(slug, context, type(exc).__name__, str(exc), started)
    except Exception as exc:  # noqa: BLE001 - collector isolation boundary
        # Parser exceptions can echo hostile input. Keep the type for diagnosis
        # without copying remote payload fragments into long-lived logs.
        logger.error(
            "collector_crashed",
            extra=context | {"error_type": type(exc).__name__},
        )
        return _failure(
            slug,
            context,
            type(exc).__name__,
            "unexpected collector failure",
            started,
            logged=True,
        )

    elapsed = time.monotonic() - started
    logger.info(
        "collector_finished",
        extra=context | {"items": len(items), "duration_seconds": round(elapsed, 3)},
    )
    return CollectionResult(slug, items=items, duration_seconds=elapsed)


def _failure(
    slug: str,
    context: dict[str, str],
    error_type: str,
    message: str,
    started: float,
    *,
    logged: bool = False,
    retry_after_seconds: float | None = None,
) -> CollectionResult:
    elapsed = time.monotonic() - started
    if not logged:
        logger.warning(
            "collector_failed",
            extra=context
            | {
                "error_type": error_type,
                "error": message,
                "duration_seconds": round(elapsed, 3),
            },
        )
    return CollectionResult(
        slug,
        error=f"{error_type}: {message}",
        error_type=error_type,
        retry_after_seconds=retry_after_seconds,
        duration_seconds=elapsed,
    )
