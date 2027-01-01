"""Retained v0.1.4 IM setup-session settled Message contract.

Nothing emits ``plugin.im.setup_session_settled`` on current hosts; retained
so v0.1.4 plugins importing these names continue to load unchanged.
"""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.gateway import IMSetupSessionState
from perdura.primitive.identities import TaskId
from pydantic import BaseModel, ConfigDict

IM_SETUP_SESSION_SETTLED: MessageName = parse_message_name(
    "plugin.im.setup_session_settled"
)


class IMSetupSessionSettled(BaseModel):
    """One terminal setup-session fact, scoped to the Task that began setup."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_task_id: TaskId
    session_id: str
    platform: str
    name: str
    status: IMSetupSessionState
    message: str = ""
    recovery_code: str = ""


__all__ = [
    "IM_SETUP_SESSION_SETTLED",
    "IMSetupSessionSettled",
]
