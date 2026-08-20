"""Database access, one class per table.

Repositories exist to keep SQL out of the services: a service reads as a
sequence of steps, and the statement that makes each step efficient lives next
to the table it touches.
"""

from app.repositories.normalized_items import NormalizedItemRepository
from app.repositories.raw_items import RawItemRepository
from app.repositories.sources import SourceRepository
from app.repositories.stories import StoryRepository

__all__ = [
    "NormalizedItemRepository",
    "RawItemRepository",
    "SourceRepository",
    "StoryRepository",
]
