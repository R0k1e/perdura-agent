"""Durable references to directed input; bodies live only in RunInbox frames."""

from __future__ import annotations

from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field


class ContextConversationInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    message_id: MessageId
    source_context_id: ContextId
    source_message_id: MessageId
    channel_id: ChannelId | None = None
    position: LogPosition
    assigned_run_id: RunId | None = None
    code_reply_consumed: bool = Field(default=False, exclude_if=lambda value: not value)


class RunCommunicationOrigin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    source_context_id: ContextId
    message_id: MessageId
