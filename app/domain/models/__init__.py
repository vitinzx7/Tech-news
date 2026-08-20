"""ORM models.

Importing this package registers every mapping on ``Base.metadata``, which is
what Alembic autogenerate and the test schema builder rely on.
"""

from app.domain.models.item import NormalizedItem, RawItem
from app.domain.models.source import Source
from app.domain.models.story import Story
from app.domain.models.topic import StoryTopic, Topic
from app.domain.models.trend import TrendSnapshot

__all__ = [
    "NormalizedItem",
    "RawItem",
    "Source",
    "Story",
    "StoryTopic",
    "Topic",
    "TrendSnapshot",
]
