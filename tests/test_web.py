"""Delivery checks for the same-origin news interface."""

from __future__ import annotations

from httpx import AsyncClient


async def test_home_serves_the_news_interface(client: AsyncClient) -> None:
    response = await client.get("/")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"
    assert "<title>Tech Signals</title>" in response.text
    assert "/assets/app.js" in response.text
    assert "Content-Security-Policy" in response.headers


async def test_news_assets_are_available(client: AsyncClient) -> None:
    response = await client.get("/assets/app.css")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")
    assert "--forest" in response.text
