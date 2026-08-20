"""Persistence for the ingest log."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime
from itertools import batched

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.domain.models import RawItem
from app.repositories.normalized_items import INSERT_CHUNK_SIZE

#: The columns a collector fills in. ``collected_at`` and the audit timestamps
#: are left to the database so every row is stamped by one clock.
_INSERT_COLUMNS = (
    "id",
    "source_id",
    "external_id",
    "item_type",
    "title",
    "content",
    "author",
    "url",
    "published_at",
    "raw_metadata",
)


class RawItemRepository:
    """Reads and writes ``raw_items``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def store(self, items: Sequence[RawItem]) -> list[uuid.UUID]:
        """Insert items, ignoring those already ingested. Returns the new ids.

        ``ON CONFLICT DO NOTHING`` rather than select-then-insert: re-polling
        a source is the normal case, not the exception, and checking first
        would be both slower and racy.

        Chunked because a multi-row INSERT spends one bind parameter per
        column per row, and the driver refuses past 32767. Without this, a
        large enough poll fails *before* anything is recorded and the next
        poll fetches exactly the same doomed batch.
        """
        inserted: list[uuid.UUID] = []
        for chunk in batched(items, INSERT_CHUNK_SIZE):
            values = [
                {column: getattr(item, column) for column in _INSERT_COLUMNS} for item in chunk
            ]
            statement = (
                pg_insert(RawItem)
                .values(values)
                .on_conflict_do_nothing(index_elements=["source_id", "external_id"])
                .returning(RawItem.id)
            )
            result = await self._session.execute(statement)
            inserted.extend(result.scalars())
        return inserted

    async def fetch_pending(self, limit: int) -> list[RawItem]:
        """Claim raw items that still need normalizing.

        ``FOR UPDATE SKIP LOCKED`` makes this safe to run from more than one
        worker: each claims a disjoint batch instead of two workers racing to
        normalize the same rows.
        """
        query = (
            select(RawItem)
            .where(RawItem.normalized_at.is_(None))
            # ``collected_at`` defaults to now(), which in PostgreSQL is the
            # *transaction* time -- every item from one poll shares it. The id
            # breaks the tie so the batch order is at least deterministic.
            .order_by(RawItem.collected_at, RawItem.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
            .options(undefer(RawItem.raw_metadata))
        )
        return list((await self._session.execute(query)).scalars())

    async def mark_normalized(self, item_ids: Sequence[uuid.UUID], at: datetime) -> None:
        """Take items out of the queue.

        Called for skipped items too. An item that cannot be normalized would
        otherwise be re-read on every cycle, forever.
        """
        if not item_ids:
            return
        await self._session.execute(
            update(RawItem).where(RawItem.id.in_(item_ids)).values(normalized_at=at)
        )
