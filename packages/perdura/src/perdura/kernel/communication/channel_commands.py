"""Communication channel and membership command contracts and decisions."""

from __future__ import annotations

from perdura.kernel.communication.models import ChannelDefinition, ChannelName
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    EndpointId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict

CREATE_CHANNEL = CommandName("communication.create_channel")
RENAME_CHANNEL = CommandName("communication.rename_channel")
CLOSE_CHANNEL = CommandName("communication.close_channel")
ADD_MEMBER = CommandName("communication.add_member")
REMOVE_MEMBER = CommandName("communication.remove_member")


class CreateChannel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel: ChannelDefinition
    message_id: MessageId
    occurred_at: OccurredAt


class RenameChannel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    name: ChannelName
    message_id: MessageId
    occurred_at: OccurredAt


class CloseChannel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    message_id: MessageId
    membership_message_ids: tuple[MessageId, ...]
    occurred_at: OccurredAt


class AddChannelMember(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    endpoint_id: EndpointId
    message_id: MessageId
    occurred_at: OccurredAt


class RemoveChannelMember(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    endpoint_id: EndpointId
    message_id: MessageId
    occurred_at: OccurredAt
