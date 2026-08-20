"""Dependency for the process-local metrics registry."""

from __future__ import annotations

from typing import Annotated, cast

from fastapi import Depends, Request

from app.services.metrics import MetricsRegistry


def get_metrics(request: Request) -> MetricsRegistry:
    return cast(MetricsRegistry, request.app.state.metrics)


MetricsDep = Annotated[MetricsRegistry, Depends(get_metrics)]
