"""Database wiring and application lifespan. Requires a live PostgreSQL instance."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.config import Settings
from app.database.session import Database
from app.main import create_app

pytestmark = pytest.mark.db


async def test_ping_returns_true(database: Database) -> None:
    assert await database.ping() is True


async def test_session_executes_a_query(database: Database) -> None:
    async with database.session() as session:
        result = await session.execute(text("SELECT 42"))
        assert result.scalar_one() == 42


async def test_session_is_usable_after_an_error(database: Database) -> None:
    with pytest.raises(ValueError):
        async with database.session() as session:
            await session.execute(text("SELECT 1"))
            raise ValueError("boom")

    # The connection must return to the pool cleanly rather than stay checked
    # out with an aborted transaction on it.
    async with database.session() as session:
        assert (await session.execute(text("SELECT 1"))).scalar_one() == 1


async def test_uncommitted_writes_are_discarded(database: Database) -> None:
    """``Database.session`` never commits implicitly; this pins that contract down."""
    async with database.session() as session:
        await session.execute(text("CREATE TABLE IF NOT EXISTS _rollback_probe (id int)"))
        await session.commit()

    try:
        async with database.session() as session:
            await session.execute(text("INSERT INTO _rollback_probe VALUES (1)"))

        async with database.session() as session:
            result = await session.execute(text("SELECT count(*) FROM _rollback_probe"))
            count = result.scalar_one()
        assert count == 0
    finally:
        async with database.session() as session:
            await session.execute(text("DROP TABLE _rollback_probe"))
            await session.commit()


async def test_lifespan_creates_and_disposes_the_pool(settings: Settings) -> None:
    """The only test that runs the real lifespan, which owns every resource."""
    app = create_app(settings)

    async with app.router.lifespan_context(app):
        database = app.state.db
        assert isinstance(database, Database)
        assert app.state.scheduler is None
        pool_during = database.engine.pool

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            assert (await client.get("/health/ready")).status_code == 200

    # ``dispose()`` closes every connection and installs a fresh pool; a pool
    # that survived unchanged means shutdown never ran.
    assert database.engine.pool is not pool_during


async def test_app_role_is_not_a_superuser(database: Database) -> None:
    """The API must not hold a role that can run COPY ... FROM PROGRAM."""
    async with database.session() as session:
        result = await session.execute(
            text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        )
        is_superuser = result.scalar_one()

    assert is_superuser is False


async def test_candidate_lookup_has_its_composite_gin_index(
    database: Database, migrated_schema: None
) -> None:
    del migrated_schema
    async with database.session() as session:
        extension = await session.scalar(
            text("SELECT extname FROM pg_extension WHERE extname = 'btree_gin'")
        )
        definition = await session.scalar(
            text(
                "SELECT indexdef FROM pg_indexes "
                "WHERE tablename = 'normalized_items' "
                "AND indexname = 'ix_normalized_items_tokens_published_gin'"
            )
        )

    assert extension == "btree_gin"
    assert definition is not None
    assert "USING gin (title_tokens, published_at)" in definition
