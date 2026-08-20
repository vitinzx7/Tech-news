"""Shared test fixtures.

Tests never touch the network. The only optional external dependency is a
PostgreSQL instance for the tests marked ``db``; when it is unreachable those
tests are skipped -- unless ``REQUIRE_DB=1``, which CI sets so that a missing
database is a failure rather than silent loss of coverage.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Iterator

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

from app.api.dependencies.database import get_database
from app.core.config import Settings
from app.database.session import Database
from app.main import create_app

# Only these mean "PostgreSQL is not there". Anything else -- a TypeError in
# Database.__init__, a bad engine argument -- must fail the suite loudly
# instead of turning into a green skip.
CONNECTION_ERRORS = (OSError, asyncio.TimeoutError, InterfaceError, OperationalError, DBAPIError)


def _test_settings() -> Settings:
    """Settings for the suite.

    Credentials come from the same ``.env`` the application and docker compose
    read, so ``docker compose up && pytest`` works with no extra setup. Only
    the target database is redirected. Passing the overrides as constructor
    arguments (rather than ``model_copy``) keeps full validation in play.
    """
    default_db = os.getenv("POSTGRES_DB", "techsignals")
    return Settings(
        environment="test",
        debug=True,
        log_json=False,
        log_level="WARNING",
        postgres_host=os.getenv("TEST_POSTGRES_HOST", os.getenv("POSTGRES_HOST", "localhost")),
        postgres_port=int(os.getenv("TEST_POSTGRES_PORT", os.getenv("POSTGRES_PORT", "5433"))),
        postgres_db=os.getenv("TEST_POSTGRES_DB", f"{default_db}_test"),
    )


@pytest.fixture(scope="session")
def settings() -> Settings:
    return _test_settings()


class StubDatabase:
    """Stands in for :class:`Database` in tests that must not need PostgreSQL."""

    def __init__(self, *, healthy: bool = True, error: Exception | None = None) -> None:
        self.healthy = healthy
        self.error = error

    async def ping(self) -> bool:
        if self.error is not None:
            raise self.error
        return self.healthy


@pytest.fixture
def stub_database() -> StubDatabase:
    return StubDatabase()


@pytest.fixture
def app(settings: Settings, stub_database: StubDatabase) -> Iterator[FastAPI]:
    """An application whose database dependency is overridden with a stub.

    ``lifespan`` is deliberately not run: these tests exercise routing and
    serialization, not the connection pool. The override goes through
    ``dependency_overrides`` rather than ``app.state``, so the substitution is
    visible to FastAPI instead of being a duck-typed assignment.
    """
    application = create_app(settings)
    application.dependency_overrides[get_database] = lambda: stub_database
    yield application
    application.dependency_overrides.clear()


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as http_client:
        yield http_client


@pytest.fixture
async def database(settings: Settings) -> AsyncIterator[Database]:
    """A real database connection, or a skip when PostgreSQL is unavailable."""
    db = Database(settings)
    try:
        await db.ping()
    except CONNECTION_ERRORS as exc:
        await db.dispose()
        if os.getenv("REQUIRE_DB") == "1":
            pytest.fail(f"REQUIRE_DB=1 but PostgreSQL is unreachable: {exc!r}")
        pytest.skip(f"PostgreSQL not available for tests: {type(exc).__name__}")
    try:
        yield db
    finally:
        await db.dispose()
