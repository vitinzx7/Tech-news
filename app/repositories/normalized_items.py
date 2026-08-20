"""Persistence for the canonical item form."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from itertools import batched

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models import NormalizedItem

_INSERT_COLUMNS = (
    "id",
    "raw_item_id",
    "source_id",
    "story_id",
    "item_type",
    "title",
    "title_fingerprint",
    "title_tokens",
    "content",
    "author",
    "url",
    "url_hash",
    "domain",
    "published_at",
    "likes",
    "comments",
    "shares",
    "score",
)


#: Well under the 32767 bind-parameter ceiling for the widest row here.
INSERT_CHUNK_SIZE = 500


class NormalizedItemRepository:
    """Reads and writes ``normalized_items``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def store(self, items: Sequence[NormalizedItem]) -> list[uuid.UUID]:
        """Insert normalized items, ignoring any that already exist.

        ``DO NOTHING`` with no target on purpose: two constraints can catch a
        repeat -- the raw item was already normalized, or this source already
        has that canonical URL -- and both mean the same thing to the caller.

        Chunked because a multi-row INSERT spends one bind parameter per
        column per row, and the driver refuses past 32767.
        """
        inserted: list[uuid.UUID] = []
        for chunk in batched(items, INSERT_CHUNK_SIZE):
            values = [
                {column: getattr(item, column) for column in _INSERT_COLUMNS} for item in chunk
            ]
            statement = (
                pg_insert(NormalizedItem)
                .values(values)
                .on_conflict_do_nothing()
                .returning(NormalizedItem.id)
            )
            result = await self._session.execute(statement)
            inserted.extend(result.scalars())
        return inserted


