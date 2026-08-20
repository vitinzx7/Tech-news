"""Process-local live events for the MVP SSE endpoint."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

EventType = Literal[
    "story.created",
    "story.updated",
    "trend.rising",
    "trend.trending",
    "trend.cooling",
]


@dataclass(frozen=True, slots=True)
class LiveEvent:
    id: int
    type: EventType
    story_id: uuid.UUID
    occurred_at: datetime
    data: dict[str, Any]


class SubscriberLimitError(RuntimeError):
    pass


class Subscription:
    def __init__(self, broker: EventBroker, queue: asyncio.Queue[LiveEvent]) -> None:
        self.queue = queue
        self._broker = broker
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._broker._remove(self.queue)
            self._closed = True


class EventBroker:
    """Fan events out to bounded queues owned by connected clients."""

    def __init__(self, *, max_subscribers: int, queue_size: int) -> None:
        if max_subscribers < 1 or queue_size < 1:
            raise ValueError("SSE subscriber and queue limits must be positive")
        self._max_subscribers = max_subscribers
        self._queue_size = queue_size
        self._subscribers: set[asyncio.Queue[LiveEvent]] = set()
        self._next_id = 1

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def subscribe(self) -> Subscription:
        if len(self._subscribers) >= self._max_subscribers:
            raise SubscriberLimitError("SSE subscriber limit reached")
        queue: asyncio.Queue[LiveEvent] = asyncio.Queue(maxsize=self._queue_size)
        self._subscribers.add(queue)
        return Subscription(self, queue)

    def publish(
        self, event_type: EventType, story_id: uuid.UUID, data: dict[str, Any] | None = None
    ) -> LiveEvent:
        event = LiveEvent(
            id=self._next_id,
            type=event_type,
            story_id=story_id,
            occurred_at=datetime.now(tz=UTC),
            data=dict(data or {}),
        )
        self._next_id += 1
        for queue in tuple(self._subscribers):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(event)
        return event

    def _remove(self, queue: asyncio.Queue[LiveEvent]) -> None:
        self._subscribers.discard(queue)


def format_sse(event: LiveEvent) -> str:
    payload = json.dumps(
        {
            "story_id": str(event.story_id),
            "occurred_at": event.occurred_at.isoformat(),
            "data": event.data,
        },
        separators=(",", ":"),
        default=str,
    )
    return f"id: {event.id}\nevent: {event.type}\ndata: {payload}\n\n"
