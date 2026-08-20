"""Collected items, in the two forms the pipeline needs.

``RawItem`` is the append-only ingest log: exactly what a collector extracted,
never rewritten. ``NormalizedItem`` is derived from it: cleaned, canonicalized
and enriched with the fields deduplication and clustering actually query.

They are separate tables because they have different lifecycles, not because
of layering dogma. Raw rows let normalization be *re-run* when the cleaning
rules improve, without re-fetching anything from the network -- and they are
the only place the original payload survives for debugging a bad parse.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.database.base import Base
from app.database.types import enum_column
from app.domain.enums import ItemType
from app.domain.limits import (
    HTTP_URL_PATTERN,
    MAX_AUTHOR_LENGTH,
    MAX_CONTENT_LENGTH,
    MAX_DOMAIN_LENGTH,
    MAX_EXTERNAL_ID_LENGTH,
    MAX_TITLE_LENGTH,
    MAX_TITLE_TOKENS,
    MAX_TOKEN_LENGTH,
    MAX_URL_LENGTH,
    truncate,
    truncate_tokens,
)
from app.domain.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.domain.models.source import Source
    from app.domain.models.story import Story

class RawItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One item exactly as a source delivered it."""

    __tablename__ = "raw_items"
    __table_args__ = (
        # The idempotency key of the whole ingest path: re-polling a source
        # cannot create a second row for the same upstream object.
        UniqueConstraint("source_id", "external_id"),
        CheckConstraint(f"url IS NULL OR url ~ '{HTTP_URL_PATTERN}'", name="url_is_http"),
        Index("ix_raw_items_source_id_collected_at", "source_id", "collected_at"),
        # The normalization work queue. A partial index keeps it the size of
        # the backlog rather than the size of the archive, and turns "what is
        # pending?" into an index scan instead of an anti-join over two
        # ever-growing tables.
        Index(
            "ix_raw_items_pending_normalization",
            "collected_at",
            postgresql_where=text("normalized_at IS NULL"),
        ),
    )

    source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sources.id", ondelete="CASCADE"), nullable=False
    )
    #: The source's own identifier (HN item id, GitHub release node id, feed GUID).
    external_id: Mapped[str] = mapped_column(String(MAX_EXTERNAL_ID_LENGTH), nullable=False)
    item_type: Mapped[ItemType] = mapped_column(enum_column(ItemType), nullable=False)

    title: Mapped[str | None] = mapped_column(String(MAX_TITLE_LENGTH), nullable=True)
    content: Mapped[str | None] = mapped_column(String(MAX_CONTENT_LENGTH), nullable=True)
    author: Mapped[str | None] = mapped_column(String(MAX_AUTHOR_LENGTH), nullable=True)
    url: Mapped[str | None] = mapped_column(String(MAX_URL_LENGTH), nullable=True)

    #: When the source says it was published. Null when the source omits it.
    published_at: Mapped[datetime | None] = mapped_column(nullable=True)
    collected_at: Mapped[datetime] = mapped_column(server_default=func.now(), nullable=False)
    #: Set once the normalizer has produced the derived row; ``NULL`` means
    #: "still queued", which is what the partial index above selects on.
    normalized_at: Mapped[datetime | None] = mapped_column(nullable=True)

    #: Source-specific extras (HN points, GitHub tag name, feed categories).
    #: Deferred: it is internal detail that must never be serialized by
    #: accident, so reading it has to be an explicit ``undefer``.
    raw_metadata: Mapped[dict[str, Any]] = mapped_column(
        MutableDict.as_mutable(JSONB),
        nullable=False,
        default=dict,
        server_default="{}",
        deferred=True,
    )

    source: Mapped[Source] = relationship(back_populates="raw_items", lazy="raise_on_sql")
    normalized: Mapped[NormalizedItem | None] = relationship(
        back_populates="raw_item",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise_on_sql",
    )

    @validates("external_id", "title", "content", "author", "url")
    def _cap_text(self, key: str, value: str | None) -> str | None:
        """Last-resort truncation, so no oversized value can reach the driver."""
        return truncate(value, _RAW_LIMITS[key])

    def __repr__(self) -> str:
        return f"<RawItem {self.external_id[:60]!r} type={self.item_type}>"


_RAW_LIMITS = {
    "external_id": MAX_EXTERNAL_ID_LENGTH,
    "title": MAX_TITLE_LENGTH,
    "content": MAX_CONTENT_LENGTH,
    "author": MAX_AUTHOR_LENGTH,
    "url": MAX_URL_LENGTH,
}


class NormalizedItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """The canonical, queryable form of a collected item."""

    __tablename__ = "normalized_items"
    __table_args__ = (
        CheckConstraint(
            "likes >= 0 AND comments >= 0 AND shares >= 0 AND score >= 0",
            name="metrics_non_negative",
        ),
        CheckConstraint(f"url IS NULL OR url ~ '{HTTP_URL_PATTERN}'", name="url_is_http"),
        CheckConstraint(
            f"array_length(title_tokens, 1) IS NULL OR array_length(title_tokens, 1) <= "
            f"{MAX_TITLE_TOKENS}",
            name="title_tokens_bounded",
        ),
        # Deduplication looks up candidates by canonical URL first: it is the
        # strongest signal that two items are literally the same page.
        Index("ix_normalized_items_url_hash_published", "url_hash", "published_at"),
        # ...then by an exact match on the cleaned title, which is far cheaper
        # than comparing token sets.
        Index("ix_normalized_items_fingerprint_published", "title_fingerprint", "published_at"),
        # ...and finally by shared significant words inside the event window.
        # btree_gin supplies the timestamp operator class, allowing one GIN
        # scan to apply both predicates instead of combining archive-wide token
        # hits with a separate timestamp index.
        Index(
            "ix_normalized_items_tokens_published_gin",
            "title_tokens",
            "published_at",
            postgresql_using="gin",
        ),
        Index("ix_normalized_items_story_id_published_at", "story_id", "published_at"),
        # Serves the public `source` filter *and* the foreign-key check that
        # PostgreSQL runs when a source is deleted.
        Index("ix_normalized_items_source_id_published_at", "source_id", "published_at"),
        Index("ix_normalized_items_domain_published_at", "domain", "published_at"),
        # One source cannot publish the same page twice. This is the guarantee
        # that survives a bug in the application-level serialization of the
        # normalization stage; identical *headlines* from one source stay a
        # windowed application check, because a weekly column legitimately
        # repeats its title.
        Index(
            "uq_normalized_items_source_id_url_hash",
            "source_id",
            "url_hash",
            unique=True,
            postgresql_where=text("url_hash IS NOT NULL"),
        ),
    )

    raw_item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("raw_items.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    #: Copied from the raw item on purpose: every trend query counts how many
    #: distinct sources back a story, and that must not join through raw_items.
    source_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("sources.id", ondelete="CASCADE"), nullable=False
    )
    #: Null until clustering assigns the item to a story.
    story_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("stories.id", ondelete="SET NULL"), nullable=True
    )

    item_type: Mapped[ItemType] = mapped_column(enum_column(ItemType), nullable=False)
    title: Mapped[str] = mapped_column(String(MAX_TITLE_LENGTH), nullable=False)
    #: Lowercased, punctuation-free form of the title. Equal fingerprints are
    #: an immediate duplicate; it is far cheaper to compare than the tokens.
    title_fingerprint: Mapped[str] = mapped_column(String(MAX_TITLE_LENGTH), nullable=False)
    #: Significant words of the title, stop words removed.
    title_tokens: Mapped[list[str]] = mapped_column(
        ARRAY(String(MAX_TOKEN_LENGTH)), nullable=False, default=list, server_default="{}"
    )

    content: Mapped[str | None] = mapped_column(String(MAX_CONTENT_LENGTH), nullable=True)
    author: Mapped[str | None] = mapped_column(String(MAX_AUTHOR_LENGTH), nullable=True)

    url: Mapped[str | None] = mapped_column(String(MAX_URL_LENGTH), nullable=True)
    #: SHA-256 of the canonical URL. Indexing the digest keeps the index small
    #: and side-steps btree key-length limits on pathological URLs.
    url_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: Registrable domain of the canonical URL, used as a weaker dedup signal.
    domain: Mapped[str | None] = mapped_column(String(MAX_DOMAIN_LENGTH), nullable=True)

    #: Never null: when a source omits a publication date the normalizer falls
    #: back to ``collected_at``, which is the best available estimate of
    #: recency and keeps the trend engine free of null handling.
    published_at: Mapped[datetime] = mapped_column(nullable=False, index=True)

    # Engagement, normalized across sources. Null means "this source does not
    # report this metric", which is different from zero.
    likes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    comments: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shares: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Upvotes, points or stars, depending on the source.
    score: Mapped[int | None] = mapped_column(Integer, nullable=True)

    raw_item: Mapped[RawItem] = relationship(back_populates="normalized", lazy="raise_on_sql")
    source: Mapped[Source] = relationship(back_populates="normalized_items", lazy="raise_on_sql")
    story: Mapped[Story | None] = relationship(back_populates="items", lazy="raise_on_sql")

    @validates("title", "title_fingerprint", "content", "author", "url", "domain")
    def _cap_text(self, key: str, value: str | None) -> str | None:
        return truncate(value, _NORMALIZED_LIMITS[key])

    @validates("title_tokens")
    def _cap_tokens(self, _key: str, value: list[str] | None) -> list[str]:
        return truncate_tokens(value)

    def __repr__(self) -> str:
        return f"<NormalizedItem {self.title[:40]!r}>"


_NORMALIZED_LIMITS = {
    "title": MAX_TITLE_LENGTH,
    "title_fingerprint": MAX_TITLE_LENGTH,
    "content": MAX_CONTENT_LENGTH,
    "author": MAX_AUTHOR_LENGTH,
    "url": MAX_URL_LENGTH,
    "domain": MAX_DOMAIN_LENGTH,
}
