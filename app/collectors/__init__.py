"""Source integrations."""

from app.collectors.base import CollectionResult, Collector, run_collector
from app.collectors.registry import COLLECTORS, UnknownCollectorError, build_collector

__all__ = [
    "COLLECTORS",
    "CollectionResult",
    "Collector",
    "UnknownCollectorError",
    "build_collector",
    "run_collector",
]
