"""The retained definition of the Message a settled setup session once emitted.

Nothing produces `plugin.im.setup_session_settled`: a settled session
reaches the Run that began it through the `IMSetupHandle` that owns it. The
definition and its reducer stay so every
byte an older build wrote still decodes, and it has no presentation because no
Agent is shown one again.
"""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.plugin.im_setup_session import (
    IM_SETUP_SESSION_SETTLED,
    IMSetupSessionSettled,
)
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel


def _no_state_authority(state: BaseModel, message: Message) -> BaseModel:
    """A settled-session fact is owner-task input; it owns no durable state."""

    del message
    return state


def build_im_setup_session_settled_definition(
    *, scope: MessageScope
) -> MessageDefinition:
    """Build the one retained settled-session fact definition."""

    return MessageDefinition(
        name=IM_SETUP_SESSION_SETTLED,
        scope=scope,
        payload=IMSetupSessionSettled,
        schema_version=SchemaVersion(1),
        reducer=_no_state_authority,
    )


__all__ = ["build_im_setup_session_settled_definition"]
