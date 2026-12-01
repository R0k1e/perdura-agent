"""The retained payload of the Message a settled IM setup session once emitted.

IM onboarding is asynchronous: a person scans a code or completes a
verification at a time no Step can predict. A settled session reaches the Task that
began it through the `IMSetupHandle` that owns it, so nothing produces
`plugin.im.setup_session_settled`. This payload stays because the Message definition
that keeps retained logs decodable is declared against it
(`perdura.plugins.builtin.im.setup_session_settled_message`).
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
