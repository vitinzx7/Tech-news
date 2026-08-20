"""Retry policy: what is retried, what is not, and how long it waits."""

from __future__ import annotations

import pytest

from app.core.http import PermanentHttpError, RateLimitedError, TransientHttpError
from app.core.retry import with_retries


async def _run(operation: object, **overrides: object) -> object:
    defaults = {"attempts": 3, "base_delay": 0.001, "max_delay": 0.005, "description": "test"}
    return await with_retries(operation, **(defaults | overrides))  # type: ignore[arg-type]


async def test_a_transient_failure_is_retried_until_it_succeeds() -> None:
    calls = 0

    async def operation() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise TransientHttpError("try again")
        return "ok"

    assert await _run(operation) == "ok"
    assert calls == 3


async def test_the_last_transient_failure_is_raised() -> None:
    calls = 0

    async def operation() -> str:
        nonlocal calls
        calls += 1
        raise TransientHttpError(f"failure {calls}")

    with pytest.raises(TransientHttpError, match="failure 3"):
        await _run(operation)
    assert calls == 3


async def test_a_permanent_failure_is_not_retried() -> None:
    """Retrying a 404 only multiplies load on a source that said no."""
    calls = 0

    async def operation() -> str:
        nonlocal calls
        calls += 1
        raise PermanentHttpError("gone")

    with pytest.raises(PermanentHttpError):
        await _run(operation)
    assert calls == 1


async def test_an_unexpected_exception_is_not_swallowed() -> None:
    async def operation() -> str:
        raise ValueError("bug")

    with pytest.raises(ValueError, match="bug"):
        await _run(operation)


async def test_a_rate_limit_hint_is_never_undercut(monkeypatch: pytest.MonkeyPatch) -> None:
    """Jitter must sit above the server's window, not inside it.

    Full jitter over the hint would sleep a uniform fraction of it and land
    back inside the closed window on almost every retry -- against GitHub's
    60-requests-per-hour quota, that is the difference between backing off and
    hammering.
    """
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr("app.core.retry.asyncio.sleep", fake_sleep)

    async def operation() -> str:
        raise RateLimitedError("slow down", retry_after=2.0)

    with pytest.raises(RateLimitedError):
        await _run(operation, attempts=6, base_delay=0.5, max_delay=10.0)

    assert len(delays) == 5
    assert all(delay >= 2.0 for delay in delays)
    assert all(delay <= 2.5 for delay in delays)


async def test_the_delay_never_exceeds_the_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hostile Retry-After must not park the collector for hours."""
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr("app.core.retry.asyncio.sleep", fake_sleep)

    async def operation() -> str:
        raise RateLimitedError("slow down", retry_after=9999.0)

    with pytest.raises(RateLimitedError):
        await _run(operation, attempts=2, max_delay=0.5)

    assert delays == [0.5]


async def test_plain_backoff_uses_full_jitter(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a hint, spread retries out so failed sources do not sync up."""
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    monkeypatch.setattr("app.core.retry.asyncio.sleep", fake_sleep)

    async def operation() -> str:
        raise TransientHttpError("nope")

    with pytest.raises(TransientHttpError):
        await _run(operation, attempts=8, base_delay=1.0, max_delay=4.0)

    assert all(0 <= delay <= 4.0 for delay in delays)
    # Uniform draws must not all collapse onto the ceiling.
    assert len(set(delays)) > 1


async def test_zero_attempts_is_a_programming_error() -> None:
    async def operation() -> str:
        return "never"

    with pytest.raises(ValueError, match="at least 1"):
        await _run(operation, attempts=0)
