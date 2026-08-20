"""Application entrypoint.

``create_app`` is a factory and the module has no import-time side effects:
importing it must not configure logging or open a connection pool, otherwise
tests and tooling inherit whatever the first import happened to set up.
Uvicorn is pointed at the factory with ``--factory``.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app import __version__, web
from app.api.routes import health, metrics, signals
from app.core.config import Settings, get_settings
from app.core.events import EventBroker
from app.core.http import SafeHttpClient
from app.core.logging import configure_logging
from app.database.session import Database
from app.services.metrics import MetricsRegistry
from app.services.pipeline import ContinuousPipeline
from app.services.scheduler import PipelineScheduler

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Own the database, HTTP transport and continuous pipeline task."""
    settings: Settings = app.state.settings
    configure_logging(settings)
    app.state.db = Database(settings)
    app.state.scheduler = None
    http_client: SafeHttpClient | None = None
    scheduler: PipelineScheduler | None = None
    try:
        if settings.scheduler_enabled:
            http_client = SafeHttpClient(settings)
            pipeline = ContinuousPipeline(
                app.state.db,
                http_client,
                settings,
                app.state.events,
            )
            scheduler = PipelineScheduler(pipeline, settings, app.state.metrics)
            app.state.pipeline = pipeline
            app.state.scheduler = scheduler
            scheduler.start()
        logger.info(
            "application_started",
            extra={
                "environment": settings.environment,
                "version": __version__,
                "scheduler_enabled": settings.scheduler_enabled,
            },
        )
        yield
    finally:
        if scheduler is not None:
            await scheduler.stop()
        if http_client is not None:
            await http_client.aclose()
        await app.state.db.dispose()
        logger.info("application_stopped")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        summary="What is happening, and what is starting to trend, in technology.",
        lifespan=lifespan,
        debug=settings.debug,
    )
    app.state.settings = settings
    app.state.events = EventBroker(
        max_subscribers=settings.sse_max_subscribers,
        queue_size=settings.sse_queue_size,
    )
    app.state.metrics = MetricsRegistry(max_sources=settings.metrics_max_sources)
    app.mount("/assets", StaticFiles(directory=web.STATIC_DIRECTORY), name="assets")
    app.include_router(web.router)
    app.include_router(health.router)
    app.include_router(metrics.router)
    app.include_router(signals.router)
    return app
