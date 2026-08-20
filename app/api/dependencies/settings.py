"""Settings dependency.

Routes read configuration from the application they are mounted on rather than
from the global singleton, so a test (or a second app in the same process) can
run with its own configuration.
"""

from __future__ import annotations

from typing import Annotated, cast

from fastapi import Depends, Request

from app.core.config import Settings


def get_app_settings(request: Request) -> Settings:
    return cast(Settings, request.app.state.settings)


SettingsDep = Annotated[Settings, Depends(get_app_settings)]
