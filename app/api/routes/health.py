"""Liveness and readiness endpoints.

``/health`` answers "is the process alive?" and must never depend on an
external system, otherwise an orchestrator would restart a healthy API just
because the database blinked. ``/health/ready`` answers "can this instance
serve traffic?" and therefore does touch the database.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Response, status

from app import __version__
from app.api.dependencies.database import DatabaseDep
from app.api.dependencies.settings import SettingsDep
from app.schemas.health import HealthResponse, ReadinessResponse

logger = logging.getLogger(__name__)

router = APIRouter(tags=["health"])


def _no_store(response: Response) -> None:
    """Probes must never be cached: a stale 'ready' outlives the outage it hides."""
    response.headers["Cache-Control"] = "no-store"


@router.get("/health", response_model=HealthResponse, summary="Liveness probe")
async def health(settings: SettingsDep, response: Response) -> HealthResponse:
    _no_store(response)
    # Version and environment help during development but tell an unauthenticated
    # caller exactly which release to look up advisories for, so production
    # answers with the liveness bit alone.
    if settings.is_production:
        return HealthResponse(status="ok")
    return HealthResponse(
        status="ok",
        service=settings.app_name,
        version=__version__,
        environment=settings.environment,
    )


@router.get(
    "/health/ready",
    response_model=ReadinessResponse,
    summary="Readiness probe",
    responses={503: {"model": ReadinessResponse, "description": "A dependency is unavailable"}},
)
async def readiness(database: DatabaseDep, response: Response) -> ReadinessResponse:
    _no_store(response)
    try:
        database_ok = await database.ping()
    except Exception as exc:  # noqa: BLE001 - a probe must report, never raise
        # Log the type only: driver messages can echo the DSN, password included.
        logger.warning("readiness_check_failed", extra={"error_type": type(exc).__name__})
        database_ok = False

    if not database_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return ReadinessResponse(status="ready" if database_ok else "not_ready", database=database_ok)
