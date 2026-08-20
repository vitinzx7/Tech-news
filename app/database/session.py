"""Async engine and session management.

The engine is owned by a :class:`Database` instance created during application
startup rather than by a module-level global, so tests can build an isolated
instance and dispose of it deterministically.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings


class Database:
    """Owns the connection pool and hands out sessions."""

    def __init__(self, settings: Settings) -> None:
        self._ping_timeout = settings.db_connect_timeout
        self._engine: AsyncEngine = create_async_engine(
            settings.database_url,
            echo=settings.db_echo,
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_pre_ping=True,
            # Without these, asyncpg waits 60s to connect and forever for a
            # statement, so a wedged database turns every request into a held
            # pool slot until the pool is exhausted.
            pool_timeout=settings.db_pool_timeout,
            connect_args={
                "timeout": settings.db_connect_timeout,
                "command_timeout": settings.db_connect_timeout,
            },
        )
        self._session_factory = async_sessionmaker(
            bind=self._engine,
            expire_on_commit=False,
            autoflush=False,
        )

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """Yield a session that is closed (and its transaction discarded) on exit.

        There is no implicit commit: callers that write must call
        ``session.commit()`` themselves, otherwise the work is rolled back when
        the connection returns to the pool.
        """
        async with self._session_factory() as session:
            yield session

    async def ping(self) -> bool:
        """Return ``True`` when the database answers a trivial query.

        Bounded by an explicit timeout on top of the driver's, because the
        readiness probe is called by orchestrators that give up in seconds.
        """
        async with asyncio.timeout(self._ping_timeout):
            async with self._engine.connect() as connection:
                result = await connection.execute(text("SELECT 1"))
                return result.scalar_one() == 1

    async def dispose(self) -> None:
        await self._engine.dispose()
