"""Technology subject areas, and their link to stories."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, Float, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.ext.associationproxy import AssociationProxy, association_proxy
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base
from app.domain.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:
    from app.domain.models.story import Story


class StoryTopic(Base):
    """Association row between a story and a topic.

    A mapped class rather than a bare ``Table``: ``confidence`` has to be
    *written* by the classifier, and a plain ``secondary`` relationship gives
    no way to set columns on the association -- every row would silently take
    the server default, which is how a scored classifier turns into a constant.
    """

    __tablename__ = "story_topics"

    story_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("stories.id", ondelete="CASCADE"), primary_key=True
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("topics.id", ondelete="CASCADE"),
        primary_key=True,
        # The primary key serves story -> topic. This serves topic -> story,
        # which is what `/v1/topics/{topic}/trends` and the cascade check need.
        index=True,
    )
    #: How strongly the classifier believes the story belongs to the topic.
    confidence: Mapped[float] = mapped_column(
        Float, nullable=False, default=1.0, server_default="1.0"
    )

    __table_args__ = (
        CheckConstraint("confidence >= 0 AND confidence <= 1", name="confidence_range"),
    )

    story: Mapped[Story] = relationship(back_populates="topic_links", lazy="raise_on_sql")
    topic: Mapped[Topic] = relationship(back_populates="story_links", lazy="raise_on_sql")


class Topic(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A subject area such as ``artificial-intelligence`` or ``cybersecurity``."""

    __tablename__ = "topics"

    slug: Mapped[str] = mapped_column(String(60), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    story_links: Mapped[list[StoryTopic]] = relationship(
        back_populates="topic",
        cascade="all, delete-orphan",
        passive_deletes=True,
        lazy="raise_on_sql",
    )
    stories: AssociationProxy[list[Story]] = association_proxy("story_links", "story")

    def __repr__(self) -> str:
        return f"<Topic {self.slug}>"
