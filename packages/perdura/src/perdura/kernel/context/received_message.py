"""A receiver's input reference to the sole Message in its Channel owner's store."""

from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.notice.message import (
    Message,
    MessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
)
from perdura.kernel.context.routing import DeliveryRouting
from perdura.kernel.inbox.frame import RunInboxFrame
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.message_log import FramedMessage
from perdura.primitive.identities import (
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
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    source_context_id: ContextId
    source_message_id: MessageId
    source_frame: RunInboxFrame
    channel: ChannelDefinition
    endpoints: tuple[CommunicationEndpoint, ...]
    members: tuple[EndpointId, ...]
    attachments: tuple[ResourceAttachment, ...]
    # Source, target and basis of this delivery. Absent on receipts recorded
    # before deliveries stated their basis.
    routing: DeliveryRouting | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The flags of the sender's work, absent when they are not known.
    request_flags: RequestFlags | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    def source_framed_message(
        self, definitions: EffectiveMessageDefinitionRegistry
    ) -> FramedMessage:
        version, message = self.source_frame.framed_message(definitions)
        payload = require_closed_frozen_model_instance(
            message.data, model_type=MessagePosted, location="received_message.source"
        )
        return version, Message(
            meta=message.meta,
            data=payload.model_copy(update={"attachments": self.attachments}),
        )


class ReceiveContextMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    payload: ContextMessageReceived
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource
