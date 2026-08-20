"""Shared test fixtures.

Tests never touch the network. The only optional external dependency is a
PostgreSQL instance for the tests marked ``db``; when it is unreachable those
tests are skipped -- unless ``REQUIRE_DB=1``, which CI sets so that a missing
database is a failure rather than silent loss of coverage.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies.database import get_database
from app.core.config import Settings
from app.core.http import SafeHttpClient
from app.database.session import Database
from app.main import create_app

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Only these mean "PostgreSQL is not there". Anything else -- a TypeError in
# Database.__init__, a bad engine argument, a migration that fails to apply --
# must fail the suite loudly instead of turning into a green skip. DBAPIError
# is deliberately absent: it is the parent of ProgrammingError, DataError and
# IntegrityError, so catching it would swallow every real database failure.
CONNECTION_ERRORS = (OSError, asyncio.TimeoutError, InterfaceError, OperationalError)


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
        scheduler_enabled=False,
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


def _alembic_config(settings: Settings) -> Config:
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    # Passed as an attribute rather than a DSN string: the DSN must never go
    # through ConfigParser (see migrations/env.py).
    config.attributes["settings"] = settings
    return config


@pytest.fixture(scope="session")
def migrated_schema(settings: Settings) -> None:
    """Bring the test database to head.

    Running the real migrations -- rather than ``Base.metadata.create_all`` --
    means every database test also proves that the migrations still produce
    the schema the models expect.
    """
    # The suite applies committed DDL to whatever the environment points at.
    # Without this guard a stale POSTGRES_* export -- or a typo in
    # TEST_POSTGRES_DB -- silently migrates the development, or a production,
    # database. Naming is the only thing separating them, so check the name.
    if not settings.postgres_db.endswith("_test"):
        pytest.fail(
            f"refusing to migrate {settings.postgres_db!r}: the test database "
            "name must end with '_test'"
        )
    try:
        command.upgrade(_alembic_config(settings), "head")
    except CONNECTION_ERRORS:
        # The `database` fixture turns this into a skip (or a failure under
        # REQUIRE_DB=1) with a clearer message.
        return


@pytest.fixture
async def session(database: Database, migrated_schema: None) -> AsyncIterator[AsyncSession]:
    """A session whose writes are always rolled back.

    The session joins an outer transaction and uses savepoints, so tests can
    call ``commit()`` and observe its effects while the database is still left
    exactly as it was found.
    """
    async with database.engine.connect() as connection:
        transaction = await connection.begin()
        async_session = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield async_session
        finally:
            await async_session.close()
            await transaction.rollback()



@pytest.fixture
def collector_settings() -> Settings:
    """Hermetic settings for collector and HTTP tests.

    ``http_allow_private_hosts`` is on because the mock transport never opens
    a socket: without it every test would pay a real DNS lookup for
    ``hacker-news.firebaseio.com``. The address filter itself is tested
    directly, with literal IPs, in ``test_http_client.py``.
    """
    return Settings(
        _env_file=None,
        environment="test",
        debug=False,
        postgres_password=SecretStr("unused-by-these-tests"),
        http_allow_private_hosts=True,
        http_max_response_bytes=8192,
        collector_retry_attempts=2,
        collector_retry_base_delay=0.001,
        collector_retry_max_delay=0.002,
        collector_max_concurrency=4,
    )


def mock_client(
    settings: Settings, handler: Callable[[httpx.Request], httpx.Response]
) -> SafeHttpClient:
    """A :class:`SafeHttpClient` whose transport is a function, not a socket."""
    return SafeHttpClient(settings, transport=httpx.MockTransport(handler))
