"""The ingest half of the pipeline: store what was collected, then normalize it.

Two steps, deliberately separate:

``store`` writes exactly what the collectors returned and nothing else. It is
idempotent, so re-polling a source is free, and it never fails on a repeat.

``normalize_pending`` reads that queue and derives the canonical rows. Keeping
it separate is what makes normalization *replayable*: clearing
``normalized_at`` re-runs the whole corpus through improved cleaning rules
without a single network request.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.domain.models import NormalizedItem, RawItem
from app.repositories import NormalizedItemRepository, RawItemRepository
from app.services.deduplication import Signature, find_same_item, is_same_item
from app.services.normalization import normalize

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class IngestionReport:
    """What one call actually did. Every number answers an operator question."""

    received: int = 0
    stored: int = 0
    already_known: int = 0

    def __add__(self, other: IngestionReport) -> IngestionReport:
        return IngestionReport(
            received=self.received + other.received,
            stored=self.stored + other.stored,
            already_known=self.already_known + other.already_known,
        )


@dataclass(slots=True)
class NormalizationReport:
    processed: int = 0
    created: int = 0
    unusable: int = 0
    repeats: int = 0

    def __add__(self, other: NormalizationReport) -> NormalizationReport:
        return NormalizationReport(
            processed=self.processed + other.processed,
            created=self.created + other.created,
            unusable=self.unusable + other.unusable,
            repeats=self.repeats + other.repeats,
        )


#: Arbitrary but fixed: the key identifies "the normalization stage", nothing
#: else in this system takes advisory locks.
NORMALIZATION_LOCK_KEY = 0x7EC45164


class IngestionService:
    """Moves items from "collected" to "queryable".

    Nothing here commits. The caller owns the transaction boundary, and the
    intended one is: commit after ``store`` -- it is idempotent and cheap to
    keep -- then normalize in a fresh transaction, so a normalization failure
    costs the derived rows and not the poll that fetched them.
    """

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self._session = session
        self._settings = settings
        self._raw_items = RawItemRepository(session)
        self._normalized_items = NormalizedItemRepository(session)

    async def _acquire_lock(self) -> bool:
        result = await self._session.execute(
            text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": NORMALIZATION_LOCK_KEY}
        )
        return bool(result.scalar_one())

    async def store(self, items: Sequence[RawItem]) -> IngestionReport:
        """Persist collected items, skipping any already ingested."""
        stored = await self._raw_items.store(items)
        report = IngestionReport(
            received=len(items), stored=len(stored), already_known=len(items) - len(stored)
        )
        logger.info(
            "raw_items_stored",
            extra={
                "received": report.received,
                "stored": report.stored,
                "already_known": report.already_known,
            },
        )
        return report

    async def normalize_pending(self, limit: int) -> NormalizationReport:
        """Normalize a batch of the ingest queue.

        Runs single-writer. ``FOR UPDATE SKIP LOCKED`` stops two workers
        normalizing the same *raw* row, but it does nothing for
        deduplication: worker A's insert is invisible to worker B's lookup
        until A commits, so both would happily create a normalized row for the
        same publication. Taking a transaction-scoped advisory lock makes the
        stage serial by construction; a second worker returns an empty report
        rather than blocking.
        """
        if not await self._acquire_lock():
            logger.debug("normalization_already_running")
            return NormalizationReport()

        limit = max(1, min(limit, self._settings.normalization_batch_limit))
        pending = await self._raw_items.fetch_pending(limit)
        if not pending:
            return NormalizationReport()

        report = NormalizationReport(processed=len(pending))
        normalized: list[NormalizedItem] = []
        accepted: list[Signature] = []
        window = timedelta(hours=self._settings.dedup_window_hours)

        for raw_item in pending:
            candidate = normalize(raw_item)
            if candidate is None:
                report.unusable += 1
                continue

            signature = Signature.of(candidate)
            # The same source published this twice under different identifiers.
            # Two *sources* reporting the same story is a different thing
            # entirely, and is never collapsed here.
            #
            # Both halves are needed: the stored rows catch a repeat across
            # polls, and the batch catches one within a single poll -- nothing
            # has been inserted yet at this point, so the query cannot see it.
            if any(is_same_item(signature, earlier, window=window) for earlier in accepted):
                report.repeats += 1
                continue
            if await find_same_item(self._session, signature, self._settings) is not None:
                report.repeats += 1
                continue

            accepted.append(signature)
            normalized.append(candidate)

        created = await self._normalized_items.store(normalized)
        report.created = len(created)
        # Everything in the batch leaves the queue, including what was
        # skipped: otherwise an unusable item is re-read on every cycle.
        await self._raw_items.mark_normalized(
            [item.id for item in pending], datetime.now(tz=UTC)
        )

        logger.info(
            "raw_items_normalized",
            extra={
                "processed": report.processed,
                # `created` is reserved by logging.LogRecord and raises a
                # KeyError when INFO is enabled in the running application.
                "normalized_created": report.created,
                "unusable": report.unusable,
                "repeats": report.repeats,
            },
        )
        return report
