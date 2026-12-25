"""Communication message-posting command contracts and decision."""

from __future__ import annotations

from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.plugin.channel import CommunicationSource
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.messages import (
    ProviderTarget,
)
from perdura.kernel.communication.models import MessageAddressing, MessageContent
from perdura.kernel.delivery.models import GreetedActivation
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    EndpointId,
    MessageId,
    OccurredAt,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field

POST_MESSAGE = CommandName("communication.post_message")


class DirectDeliveryTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    endpoint_id: EndpointId
    provider_target: ProviderTarget


class PostCommunicationMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    channel_id: ChannelId
    sender_endpoint_id: EndpointId
    content: MessageContent
    attachments: tuple[ResourceAttachment, ...]
    message_id: MessageId
    occurred_at: OccurredAt
    reply_to: MessageId | None
    origin: CommunicationSource | None
    delivery_targets: tuple[DirectDeliveryTarget, ...] = ()
    caused_by: MessageId | None = None
    addressing: MessageAddressing = MessageAddressing.DIRECTED
    alert: bool = False
    # The CodeRun that posted it; absent for every other author.
    code_run_id: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # What a parent's narrower work lets the child do for it.
    request_flags: RequestFlags | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # The activation of an IM account this Message greets the person for.
    greets_for: GreetedActivation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    receiving_run_id: RunId | None = None
    expected_members: tuple[EndpointId, ...] | None = None
