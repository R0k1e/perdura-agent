"""Communication endpoint command contracts and decisions."""

from __future__ import annotations

from perdura.kernel.communication.models import CommunicationEndpoint
from perdura.primitive.identities import CommandName, EndpointId, MessageId, OccurredAt
from pydantic import BaseModel, ConfigDict

REGISTER_ENDPOINT = CommandName("communication.register_endpoint")
REMOVE_ENDPOINT = CommandName("communication.remove_endpoint")


class RegisterEndpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    endpoint: CommunicationEndpoint
    message_id: MessageId
    occurred_at: OccurredAt


class RemoveEndpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    endpoint_id: EndpointId
    message_id: MessageId
    membership_message_ids: tuple[MessageId, ...]
    occurred_at: OccurredAt
