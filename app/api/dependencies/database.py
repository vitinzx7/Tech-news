"""Request-scoped database dependencies."""

from __future__ import annotations

from typing import Annotated, cast

from fastapi import Depends, Request

from app.database.session import Database


def get_database(request: Request) -> Database:
    """Return the ``Database`` created during application startup.

    ``request.app.state`` is typed as ``Any`` by Starlette, so the cast is
    where the (unchecked) assumption is made explicit rather than hidden
    behind a return annotation.
    """
    return cast(Database, request.app.state.db)


DatabaseDep = Annotated[Database, Depends(get_database)]
