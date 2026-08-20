"""Historical score samples, one row per story per calculation."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Float,
    ForeignKey,
    Integer,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base
from app.domain.models.mixins import UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.domain.models.story import Story


class TrendSnapshot(UUIDPrimaryKeyMixin, Base):
    """One measurement of a story's standing at a point in time.

    Without history there is no way to tell 10 -> 25 -> 50 (rising) from a
    steady 92 -> 92 -> 91 (already big). The rising score is computed from
    these rows, so they are the raw material of ``/v1/rising``, not an audit
    log. There is no ``updated_at``: a snapshot is immutable by definition.
    """

    __tablename__ = "trend_snapshots"
    __table_args__ = (
        CheckConstraint("score >= 0 AND score <= 100", name="score_range"),
        CheckConstraint("rising_score >= 0 AND rising_score <= 100", name="rising_score_range"),
        CheckConstraint(
            "sources_count >= 0 AND items_count >= 0 AND engagement >= 0",
            name="counters_non_negative",
        ),
        # Doubles as the only read shape ("the last N samples for this
        # story") and as an idempotency key: the trend engine floors
        # ``calculated_at`` to its run interval, so a retried or double-fired
        # job conflicts instead of silently doubling the sample density that
        # the rising score is a derivative of.
        UniqueConstraint("story_id", "calculated_at"),
    )

    story_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("stories.id", ondelete="CASCADE"), nullable=False
    )

    score: Mapped[float] = mapped_column(Float, nullable=False)
    rising_score: Mapped[float] = mapped_column(Float, nullable=False)
    sources_count: Mapped[int] = mapped_column(Integer, nullable=False)
    items_count: Mapped[int] = mapped_column(Integer, nullable=False)
    engagement: Mapped[int] = mapped_column(BigInteger, nullable=False)
    calculated_at: Mapped[datetime] = mapped_column(server_default=func.now(), nullable=False)

    story: Mapped[Story] = relationship(back_populates="snapshots", lazy="raise_on_sql")

    def __repr__(self) -> str:
        return f"<TrendSnapshot story={self.story_id} score={self.score:.1f}>"
