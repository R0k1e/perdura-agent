"""The closed public shape every IM setup answer is read through.

Each ``IMSetupHandle`` round returns this model's value. Every field comes
from the ABI setup-state projection; a setup failure is its
``status``, ``message`` and ``recovery_code``, with ``missing_fields`` for
incomplete submissions. Activation facts belong to
``IMActivationResult``.
"""

from __future__ import annotations

from perdura.abi.plugin.gateway import IMSetupSessionState
from pydantic import BaseModel, ConfigDict, Field


class IMSetupState(BaseModel):
    """Closed public onboarding state shared by all IM setup surfaces."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str
    platform: str
    name: str
    status: IMSetupSessionState
    guide: str = ""
    message: str = ""
    recovery_code: str = ""
    missing_fields: list[str] = Field(default_factory=list)
    artifacts: dict[str, str] = Field(default_factory=dict)
    expire_at: float | None = None
    user_visible_instruction: str = ""


__all__ = ["IMSetupState"]
