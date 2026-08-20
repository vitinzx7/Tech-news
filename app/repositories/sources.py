"""Atomic scheduling operations over configured sources."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models import Source


class SourceRepository:
    """Claim sources whose individual polling interval has elapsed."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def claim_due(self, *, now: datetime, limit: int) -> list[Source]:
        """Lease due sources by advancing ``last_polled_at`` atomically.

        ``FOR UPDATE SKIP LOCKED`` lets several application replicas cooperate:
        each receives a disjoint set. The timestamp is advanced before network
        I/O so a failed source respects its interval instead of being hammered
        on every scheduler tick.
        """
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("source claim time must be timezone-aware")
        limit = max(1, min(limit, 100))
        due_at = (
            Source.last_polled_at
            + Source.poll_interval_seconds * text("INTERVAL '1 second'")
        )
        query = (
            select(Source)
            .where(
                Source.enabled.is_(True),
                or_(Source.last_polled_at.is_(None), due_at <= now),
            )
            .order_by(Source.last_polled_at.asc().nullsfirst(), Source.slug)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        sources = list((await self._session.execute(query)).scalars())
        for source in sources:
            source.last_polled_at = now
        await self._session.flush()
        return sources

    async def advance_last_polled_at(self, source_id: uuid.UUID, at: datetime) -> None:
        """Move a source's next eligibility later without shortening a lease."""
        if at.tzinfo is None or at.utcoffset() is None:
            raise ValueError("source deferral time must be timezone-aware")
        await self._session.execute(
            update(Source)
            .where(Source.id == source_id)
            .values(last_polled_at=func.greatest(Source.last_polled_at, at))
        )
