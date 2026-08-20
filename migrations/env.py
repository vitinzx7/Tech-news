"""Alembic environment, driven by the application settings.

Migrations run through the same async driver as the application, which avoids
carrying a second (synchronous) PostgreSQL driver just for tooling.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.database.base import Base
from app.domain import models  # noqa: F401 - imported for its side effect: model registration

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# The DSN is never written into the Alembic config: ``set_main_option`` goes
# through ConfigParser, which performs ``%`` interpolation and therefore
# crashes on any password containing a percent sign -- and it would keep the
# plaintext password in a long-lived object.
settings = get_settings()

target_metadata = Base.metadata


def _configure(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
    )


def run_migrations_offline() -> None:
    """Emit SQL to stdout without connecting (``alembic upgrade --sql``)."""
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _run_migrations(connection: Connection) -> None:
    _configure(connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = create_async_engine(settings.database_url, poolclass=pool.NullPool)
    async with engine.connect() as connection:
        await connection.run_sync(_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
