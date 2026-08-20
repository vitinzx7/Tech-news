"""Response schemas for the health endpoints."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: Literal["ok"] = Field(description="Always 'ok' when the process is running.")
    # Omitted in production to avoid handing out a version to fingerprint.
    service: str | None = None
    version: str | None = None
    environment: str | None = None


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    database: bool = Field(description="Whether the database answered a probe query.")
