"""A Message another Context's store holds, handed to this one."""

from perdura.abi.notice.message import MessageSource
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
    PostedCommunicationMessage,
)
from perdura.kernel.context.routing import DeliveryRouting
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict, Field

RECEIVE_CONTEXT_MESSAGE = CommandName("context.receive_message")
CONTEXT_MESSAGE_RECEIVED = parse_message_name("context.message_received")


class ContextMessageReceived(BaseModel):
    """A copy arrived. Its row, under the source's id, says what the Message is."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    source_context_id: ContextId
    source_message_id: MessageId
    channel_id: ChannelId
    # Source, target and basis of this delivery. Absent on receipts recorded
    # before deliveries stated their basis.
    routing: DeliveryRouting | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ReceiveContextMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    source_context_id: ContextId
    # As the receiver keeps it: under the source's id, in the receiver's Channel
    # and with the receiver's own files.
    message: PostedCommunicationMessage
    # What the receiver may not hold yet of that Channel.
    channel: ChannelDefinition
    endpoints: tuple[CommunicationEndpoint, ...]
    members: tuple[EndpointId, ...]
    routing: DeliveryRouting | None = None
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource
