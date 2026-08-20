"""A single real-world happening, backed by items from several sources."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, CheckConstraint, Float, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.associationproxy import AssociationProxy, association_proxy
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.database.base import Base
from app.database.types import enum_column
from app.domain.enums import StoryStatus
from app.domain.limits import MAX_TITLE_LENGTH, MAX_TITLE_TOKENS, MAX_TOKEN_LENGTH, truncate_tokens
from app.domain.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin
from app.domain.models.topic import StoryTopic

if TYPE_CHECKING:
    from app.domain.models.item import NormalizedItem
    from app.domain.models.topic import Topic
    from app.domain.models.trend import TrendSnapshot


class Story(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Several publications about the same thing, collapsed into one entity.

    ``items_count``, ``sources_count`` and ``engagement`` are maintained
    counters rather than aggregates computed on read. The ranking endpoints
    sort the whole table by score with filters applied; doing that over
    correlated subqueries would make the primary read path unusable.
    """

    __tablename__ = "stories"
    __table_args__ = (
        CheckConstraint("trend_score >= 0 AND trend_score <= 100", name="trend_score_range"),
        CheckConstraint("rising_score >= 0 AND rising_score <= 100", name="rising_score_range"),
        CheckConstraint(
            "items_count >= 0 AND sources_count >= 0 AND engagement >= 0",
            name="counters_non_negative",
        ),
        CheckConstraint("last_activity_at >= first_seen_at", name="activity_after_first_seen"),
        CheckConstraint(
            f"array_length(title_tokens, 1) IS NULL OR array_length(title_tokens, 1) <= "
            f"{MAX_TITLE_TOKENS}",
            name="title_tokens_bounded",
        ),
        # The two ranking reads, /v1/trends and /v1/rising. The status column
        # leads because it is an equality filter; the score follows because it
        # is the sort key; `id` closes the tuple so keyset pagination has a
        # unique cursor and cannot repeat or skip rows between pages.
        Index("ix_stories_trend_ranking", "status", "trend_score", "id"),
        Index("ix_stories_rising_ranking", "status", "rising_score", "id"),
        # The same reads without a status filter.
        Index("ix_stories_trend_score_id", "trend_score", "id"),
        Index("ix_stories_rising_score_id", "rising_score", "id"),
        # Clustering asks "which existing story shares words with this item?".
        Index("ix_stories_title_tokens", "title_tokens", postgresql_using="gin"),
    )

    #: The most representative member title, chosen by the clustering service.
    title: Mapped[str] = mapped_column(String(MAX_TITLE_LENGTH), nullable=False)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    title_tokens: Mapped[list[str]] = mapped_column(
        ARRAY(String(MAX_TOKEN_LENGTH)), nullable=False, default=list, server_default="{}"
    )

    first_seen_at: Mapped[datetime] = mapped_column(nullable=False)
    last_activity_at: Mapped[datetime] = mapped_column(nullable=False, index=True)

    items_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    sources_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    #: Sum of the normalized engagement of the member items.
    engagement: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default="0"
    )

    trend_score: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default="0"
    )
    rising_score: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, server_default="0"
    )
    status: Mapped[StoryStatus] = mapped_column(
        enum_column(StoryStatus),
        nullable=False,
        default=StoryStatus.NEW,
        server_default=StoryStatus.NEW.value,
    )

    items: Mapped[list[NormalizedItem]] = relationship(
        back_populates="story", passive_deletes=True, lazy="raise_on_sql"
    )
    topic_links: Mapped[list[StoryTopic]] = relationship(
        back_populates="story",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise_on_sql",
    )
    #: Convenience view over ``topic_links``; assigning a ``Topic`` here
    #: creates the association row with the default confidence.
    topics: AssociationProxy[list[Topic]] = association_proxy(
        "topic_links", "topic", creator=lambda topic: StoryTopic(topic=topic)
    )
    snapshots: Mapped[list[TrendSnapshot]] = relationship(
        back_populates="story",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise_on_sql",
    )

    @validates("title_tokens")
    def _cap_tokens(self, _key: str, value: list[str] | None) -> list[str]:
        return truncate_tokens(value)

    def __repr__(self) -> str:
        return f"<Story {self.title[:40]!r} score={self.trend_score:.1f}>"
