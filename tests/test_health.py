"""Health endpoint behaviour."""

from __future__ import annotations

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app import __version__
from app.api.dependencies.database import get_database
from app.core.config import Settings
from app.main import create_app
from tests.conftest import StubDatabase


async def test_health_returns_ok(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["version"] == __version__
    assert body["environment"] == "test"


async def test_health_is_not_cacheable(client: AsyncClient) -> None:
    response = await client.get("/health")

    assert response.headers["cache-control"] == "no-store"


async def test_health_hides_build_details_in_production(settings: Settings) -> None:
    production = settings.model_copy(update={"environment": "production", "debug": False})
    app = create_app(production)
    app.dependency_overrides[get_database] = StubDatabase

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        body = (await client.get("/health")).json()

    assert body == {"status": "ok", "service": None, "version": None, "environment": None}


async def test_health_does_not_touch_the_database(app: FastAPI, client: AsyncClient) -> None:
    app.dependency_overrides[get_database] = lambda: StubDatabase(
        error=RuntimeError("database is down")
    )

    response = await client.get("/health")

    assert response.status_code == 200


async def test_readiness_reports_ready(client: AsyncClient) -> None:
    response = await client.get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "database": True}


async def test_readiness_reports_not_ready_when_database_is_unhealthy(
    app: FastAPI, client: AsyncClient
) -> None:
    app.dependency_overrides[get_database] = lambda: StubDatabase(healthy=False)

    response = await client.get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {"status": "not_ready", "database": False}


async def test_readiness_survives_a_raising_database(app: FastAPI, client: AsyncClient) -> None:
    app.dependency_overrides[get_database] = lambda: StubDatabase(
        error=ConnectionRefusedError("no route")
    )

    response = await client.get("/health/ready")

    assert response.status_code == 503
    assert response.json()["database"] is False
