"""Operational counters for this API process."""

from __future__ import annotations

from fastapi import APIRouter, Response

from app.api.dependencies.metrics import MetricsDep
from app.schemas.metrics import MetricsResponse

router = APIRouter(tags=["metrics"])


@router.get(
    "/metrics",
    response_model=MetricsResponse,
    summary="Process-local collector and pipeline metrics",
)
async def metrics(registry: MetricsDep, response: Response) -> MetricsResponse:
    response.headers["Cache-Control"] = "no-store"
    return MetricsResponse.model_validate(registry.snapshot())
