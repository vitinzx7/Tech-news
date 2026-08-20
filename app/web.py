"""Small same-origin web interface for the public signals API."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

STATIC_DIRECTORY = Path(__file__).with_name("static")
INDEX_DOCUMENT = STATIC_DIRECTORY / "index.html"

router = APIRouter(include_in_schema=False)


@router.get("/", response_class=FileResponse)
async def home() -> FileResponse:
    """Serve the read-only news interface without creating a second application."""
    return FileResponse(
        INDEX_DOCUMENT,
        media_type="text/html",
        headers={
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                "default-src 'self'; "
                "connect-src 'self'; "
                "img-src 'self'; "
                "script-src 'self' https://unpkg.com; "
                "style-src 'self'; "
                "base-uri 'none'; "
                "form-action 'self'; "
                "frame-ancestors 'none'"
            ),
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )
