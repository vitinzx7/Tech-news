"""A configured place signals are collected from."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Boolean, CheckConstraint, Float, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base
from app.database.types import enum_column
from app.domain.enums import SourceKind
from app.domain.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.domain.models.item import NormalizedItem, RawItem


class Source(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One feed, API or account the system polls.

    A row is *configuration*, not code: ``collector`` names the implementation
    that knows how to talk to it and ``config`` carries the parameters that
    implementation needs (a feed URL, a repository list). That is what makes
    "add another RSS feed" a database insert rather than a deploy.
    """

    __tablename__ = "sources"
    __table_args__ = (
        CheckConstraint("weight > 0 AND weight <= 5", name="weight_in_range"),
        CheckConstraint("poll_interval_seconds >= 30", name="poll_interval_min"),
    )

    slug: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    kind: Mapped[SourceKind] = mapped_column(enum_column(SourceKind), nullable=False)
    #: Which collector implementation handles this source (e.g. "rss").
    collector: Mapped[str] = mapped_column(String(40), nullable=False)
    #: Collector-specific parameters (a feed URL, a repository list).
    #: Operator-controlled, never user input, and never a place for secrets:
    #: this row is reachable from every collected item, so a token stored here
    #: is one careless ``model_dump`` away from the public API. Collectors read
    #: credentials from the environment and keep only the *name* here.
    config: Mapped[dict[str, Any]] = mapped_column(
        MutableDict.as_mutable(JSONB), nullable=False, default=dict, server_default="{}"
    )

    #: Relative credibility, used by the trend engine. 1.0 is neutral.
    weight: Mapped[float] = mapped_column(
        Float, nullable=False, default=1.0, server_default="1.0"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )

    poll_interval_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=900, server_default="900"
    )
    last_polled_at: Mapped[datetime | None] = mapped_column(nullable=True)

    raw_items: Mapped[list[RawItem]] = relationship(
        back_populates="source",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise_on_sql",
    )
    normalized_items: Mapped[list[NormalizedItem]] = relationship(
        back_populates="source",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise_on_sql",
    )

    def __repr__(self) -> str:
        return f"<Source {self.slug} ({self.kind})>"

