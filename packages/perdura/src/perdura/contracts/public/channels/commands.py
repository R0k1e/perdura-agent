from __future__ import annotations

from perdura.abi.resource_attachment import ResourceAttachment
from perdura.primitive.identities import ChannelId, MessageId
from pydantic import BaseModel, ConfigDict, Field


class MessageRequest(BaseModel, frozen=True):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message: str = Field(min_length=1)
    reply_to_message_id: MessageId | None = None
    attachments: tuple[ResourceAttachment, ...] = ()


class MessageReceipt(BaseModel, frozen=True):
    message_id: MessageId


class MarkChannelSeenRequest(BaseModel, frozen=True):
    through_message_id: MessageId


class ChannelSeen(BaseModel, frozen=True):
    channel_id: ChannelId
    last_seen_info_message_id: MessageId | None


__all__ = [
    "ChannelSeen",
    "MarkChannelSeenRequest",
    "MessageReceipt",
    "MessageRequest",
]
