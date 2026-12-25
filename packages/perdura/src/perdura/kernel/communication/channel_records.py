"""What a Context records of its Channels, their members and their readers."""

from __future__ import annotations

from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
)
from perdura.kernel.messaging.command_refusal import CommandRefusal
from perdura.primitive.identities import (
    ChannelId,
    EndpointId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict


class CommunicationTransitionError(CommandRefusal, ValueError):
    """A communication Message violates state-transition invariants."""


class ChannelProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    definition: ChannelDefinition
    created_at: OccurredAt
    is_open: bool = True


class EndpointProjection(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    endpoint: CommunicationEndpoint
    registered_at: OccurredAt


class ChannelMembership(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    endpoint_id: EndpointId


class ChannelReadCursor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    reader_endpoint_id: EndpointId
    through_message_id: MessageId
    # The order of the Message the cursor stands on: see `message_order`.
    through_index: int


__all__ = [
    "ChannelMembership",
    "ChannelProjection",
    "ChannelReadCursor",
    "CommunicationTransitionError",
    "EndpointProjection",
]
