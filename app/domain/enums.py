"""Domain enumerations.

A single module rather than a package: three short enumerations do not need
one, and keeping them together makes the vocabulary of the domain readable in
one screen.

All of them are stored as ``VARCHAR`` with a ``CHECK`` constraint
(``native_enum=False``) instead of a PostgreSQL ``ENUM`` type. Adding a value
to a native enum requires ``ALTER TYPE ... ADD VALUE``, which cannot run
inside a transaction and therefore cannot be part of a normal migration; new
sources and item types are expected, so the cheap-to-migrate form wins.
"""

from __future__ import annotations

from enum import StrEnum


class SourceKind(StrEnum):
    """What *kind* of place a signal came from.

    This is the axis the trend engine measures diversity along: a story
    discussed on a forum, shipped as a release and written up by a vendor is
    more likely to be real than one amplified inside a single kind of place.
    """

    SOCIAL = "social"
    DEVELOPMENT = "development"
    NEWS = "news"
    OFFICIAL = "official"
    RESEARCH = "research"
    SECURITY = "security"


class ItemType(StrEnum):
    """The shape of an individual collected item."""

    ARTICLE = "article"
    POST = "post"
    DISCUSSION = "discussion"
    RELEASE = "release"
    REPOSITORY = "repository"


class StoryStatus(StrEnum):
    """Where a story sits in its life cycle.

    Derived from metrics only -- never from a language model. See
    ``app/services/trends.py``.
    """

    NEW = "new"
    RISING = "rising"
    TRENDING = "trending"
    STABLE = "stable"
    COOLING = "cooling"
