from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class NotificationSettingsView(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    interaction_popup_enabled: bool
    interaction_sound_enabled: bool


__all__ = ["NotificationSettingsView"]
