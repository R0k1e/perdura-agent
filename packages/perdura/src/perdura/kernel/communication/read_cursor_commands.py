"""Communication read-cursor command contracts and decisions."""

from __future__ import annotations

from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    EndpointId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict

ADVANCE_READ_CURSOR = CommandName("communication.advance_read_cursor")


class AdvanceChannelReadCursor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    reader_endpoint_id: EndpointId
    through_message_id: MessageId
    message_id: MessageId
    occurred_at: OccurredAt
