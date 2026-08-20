"""Dependency for the process-local SSE broker."""

from __future__ import annotations

from typing import Annotated, cast

from fastapi import Depends, Request

from app.core.events import EventBroker


def get_event_broker(request: Request) -> EventBroker:
    return cast(EventBroker, request.app.state.events)


EventBrokerDep = Annotated[EventBroker, Depends(get_event_broker)]
