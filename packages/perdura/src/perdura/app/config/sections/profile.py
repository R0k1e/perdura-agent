from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class ProfileSettingsView(BaseModel):
    model_config = ConfigDict(frozen=True)

    user_timezone: str | None = None
