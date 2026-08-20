"""Maps ``Source.collector`` to the class that implements it."""

from __future__ import annotations

from app.collectors.base import Collector
from app.collectors.bluesky import BlueskyCollector
from app.collectors.github import GitHubCollector
from app.collectors.hackernews import HackerNewsCollector
from app.collectors.rss import RssCollector
from app.core.config import Settings
from app.core.http import SafeHttpClient
from app.domain.models import Source

COLLECTORS: dict[str, type[Collector]] = {
    collector.name: collector
    for collector in (HackerNewsCollector, GitHubCollector, RssCollector, BlueskyCollector)
}


class UnknownCollectorError(LookupError):
    """A source names a collector implementation that does not exist."""


def build_collector(source: Source, client: SafeHttpClient, settings: Settings) -> Collector:
    try:
        collector_class = COLLECTORS[source.collector]
    except KeyError as exc:
        raise UnknownCollectorError(
            f"source {source.slug!r} names unknown collector {source.collector!r}"
        ) from exc
    return collector_class(source, client, settings)
