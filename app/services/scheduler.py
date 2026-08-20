"""Small asyncio scheduler for the continuous in-process pipeline."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from datetime import UTC, datetime
from typing import Protocol

from app.core.config import Settings
from app.services.metrics import MetricsRegistry
from app.services.pipeline import PipelineReport

logger = logging.getLogger(__name__)


class CycleRunner(Protocol):
    async def run_cycle(self) -> PipelineReport: ...


class PipelineScheduler:
    """Run one pipeline cycle per tick and stop it within a fixed budget."""

    def __init__(
        self,
        runner: CycleRunner,
        settings: Settings,
        metrics: MetricsRegistry | None = None,
    ) -> None:
        self._runner = runner
        self._metrics = metrics
        self._tick_seconds = settings.scheduler_tick_seconds
        self._shutdown_timeout = settings.scheduler_shutdown_timeout_seconds
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="tech-signals-pipeline")

    async def stop(self) -> None:
        task = self._task
        if task is None:
            return
        self._stop.set()
        try:
            async with asyncio.timeout(self._shutdown_timeout):
                await asyncio.shield(task)
        except TimeoutError:
            logger.warning("pipeline_scheduler_shutdown_timed_out")
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        except asyncio.CancelledError:
            if not task.cancelled():
                raise
        finally:
            self._task = None

    async def _run(self) -> None:
        logger.info("pipeline_scheduler_started")
        try:
            while not self._stop.is_set():
                started = time.monotonic()
                try:
                    report = await self._runner.run_cycle()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - keep future cycles alive
                    duration = time.monotonic() - started
                    if self._metrics is not None:
                        self._metrics.record_cycle_failure(
                            type(exc).__name__,
                            duration_seconds=duration,
                            failed_at=datetime.now(tz=UTC),
                        )
                    logger.error(
                        "pipeline_cycle_failed",
                        extra={
                            "error_type": type(exc).__name__,
                            "duration_seconds": round(duration, 6),
                        },
                    )
                else:
                    if self._metrics is not None:
                        self._metrics.record_pipeline(
                            report, finished_at=datetime.now(tz=UTC)
                        )

                delay = max(0.0, self._tick_seconds - (time.monotonic() - started))
                if delay == 0:
                    await asyncio.sleep(0)
                    continue
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
        finally:
            logger.info("pipeline_scheduler_stopped")
