"""Bounded retries with exponential backoff.

A dedicated helper rather than a retry library: the policy is fifteen lines
and one dependency fewer. Only :class:`TransientHttpError` is retried --
retrying a 404 or a malformed payload just multiplies the load on a source
that is telling us, correctly, to stop.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable

from app.core.http import RateLimitedError, TransientHttpError

logger = logging.getLogger(__name__)


async def with_retries[T](
    operation: Callable[[], Awaitable[T]],
    *,
    attempts: int,
    base_delay: float,
    max_delay: float,
    description: str,
) -> T:
    """Run ``operation``, retrying transient failures up to ``attempts`` times."""
    if attempts < 1:
        raise ValueError("attempts must be at least 1")

    last_error: TransientHttpError | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await operation()
        except TransientHttpError as exc:
            last_error = exc
            if attempt == attempts:
                break
            if isinstance(exc, RateLimitedError) and exc.retry_after is not None:
                # The server named a window. Jitter goes *above* it: full
                # jitter would sleep for a uniform fraction of the hint and
                # land back inside the closed window almost every time.
                delay = min(exc.retry_after + random.uniform(0, base_delay), max_delay)  # noqa: S311
            else:
                # Full jitter, so sources that failed together do not retry
                # together. Not security-sensitive, so `random` is fine.
                delay = random.uniform(0, min(base_delay * 2 ** (attempt - 1), max_delay))  # noqa: S311
            logger.info(
                "retrying_after_transient_failure",
                extra={
                    "operation": description,
                    "attempt": attempt,
                    "delay_seconds": round(delay, 2),
                    "error": str(exc),
                },
            )
            await asyncio.sleep(delay)

    assert last_error is not None
    raise last_error
