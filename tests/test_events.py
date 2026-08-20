"""The in-memory SSE broker stays bounded under slow consumers."""

import json
import uuid

import pytest

from app.core.events import EventBroker, SubscriberLimitError, format_sse


def test_slow_subscriber_keeps_only_the_newest_bounded_events() -> None:
    broker = EventBroker(max_subscribers=1, queue_size=1)
    subscription = broker.subscribe()
    first_id = uuid.uuid4()
    second_id = uuid.uuid4()

    broker.publish("story.created", first_id)
    latest = broker.publish("story.updated", second_id)

    assert subscription.queue.qsize() == 1
    assert subscription.queue.get_nowait() == latest
    subscription.close()
    assert broker.subscriber_count == 0


def test_subscriber_limit_is_enforced_before_allocating_another_queue() -> None:
    broker = EventBroker(max_subscribers=1, queue_size=1)
    subscription = broker.subscribe()

    with pytest.raises(SubscriberLimitError, match="limit"):
        broker.subscribe()

    subscription.close()


@pytest.mark.parametrize(
    ("max_subscribers", "queue_size"),
    [(0, 1), (1, 0), (-1, 1)],
)
def test_broker_refuses_unbounded_or_impossible_limits(
    max_subscribers: int, queue_size: int
) -> None:
    with pytest.raises(ValueError, match="must be positive"):
        EventBroker(max_subscribers=max_subscribers, queue_size=queue_size)


def test_sse_wire_format_contains_id_type_and_json_payload() -> None:
    broker = EventBroker(max_subscribers=1, queue_size=1)
    story_id = uuid.uuid4()
    event = broker.publish("trend.rising", story_id, {"score": 61.5})

    message = format_sse(event)
    lines = message.strip().splitlines()
    payload = json.loads(lines[2].removeprefix("data: "))

    assert lines[0] == "id: 1"
    assert lines[1] == "event: trend.rising"
    assert payload["story_id"] == str(story_id)
    assert payload["data"] == {"score": 61.5}
