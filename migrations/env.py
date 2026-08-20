"""Alembic environment, driven by the application settings.

Migrations run through the same async driver as the application, which avoids
carrying a second (synchronous) PostgreSQL driver just for tooling.
"""

from __future__ import annotations

import asyncio
from enum import StrEnum
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings
from app.database.base import Base
from app.domain import (
    enums,
    models,  # noqa: F401 - imported for its side effect: model registration
)

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# The DSN is never written into the Alembic config: ``set_main_option`` goes
# through ConfigParser, which performs ``%`` interpolation and therefore
# crashes on any password containing a percent sign -- and it would keep the
# plaintext password in a long-lived object.
# Tests inject their own settings through ``config.attributes`` so the suite
# can migrate the test database without mutating the process environment.
settings = config.attributes.get("settings") or get_settings()

target_metadata = Base.metadata

# ``Enum(create_constraint=True)`` emits its CHECK at DDL time; the constraint
# never appears as a ``CheckConstraint`` object on the metadata. Autogenerate
# therefore reflects it from the database, finds no counterpart, and proposes
# dropping it on every run. Skip exactly those, derived from the enum class
# names so the filter cannot drift from the enums themselves.
_ENUM_CONSTRAINT_SUFFIXES = frozenset(
    member.__name__.lower()
    for member in vars(enums).values()
    if isinstance(member, type) and issubclass(member, StrEnum) and member is not StrEnum
)


def _include_object(
    _object: object, name: str | None, type_: str, _reflected: bool, _compare_to: object
) -> bool:
    if type_ == "check_constraint" and name:
        return name.rsplit("_", 1)[-1] not in _ENUM_CONSTRAINT_SUFFIXES
    return True


def _configure(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        include_object=_include_object,
    )


def run_migrations_offline() -> None:
    """Emit SQL to stdout without connecting (``alembic upgrade --sql``)."""
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        include_object=_include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run_migrations(connection: Connection) -> None:
    _configure(connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    engine = create_async_engine(
        settings.database_url,
        poolclass=pool.NullPool,
        # A future ALTER TABLE needs an ACCESS EXCLUSIVE lock. Without a
        # timeout it queues behind any long-running read and then blocks every
        # query that arrives after it, for as long as that read lasts.
        connect_args={"server_settings": {"lock_timeout": "5s"}},
    )
    async with engine.connect() as connection:
        await connection.run_sync(_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
