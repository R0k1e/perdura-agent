"""The Command that posts a Message, and the one function that puts it together."""

from __future__ import annotations

from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.json import JsonObject
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.messages import (
    ProviderTarget,
)
from perdura.kernel.communication.models import (
    MessageAddressing,
    MessageContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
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
    """A Message to post, and what only the commit that posts it needs."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    message: PostedCommunicationMessage
    delivery_targets: tuple[DirectDeliveryTarget, ...] = ()
    caused_by: MessageId | None = None
    # The activation of an IM account this Message greets the person for.
    greets_for: GreetedActivation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    receiving_run_id: RunId | None = None
    expected_members: tuple[EndpointId, ...] | None = None


def new_post(
    message_id: MessageId,
    *,
    channel_id: ChannelId,
    sender: EndpointId,
    says: str | MessageContent,
    at: OccurredAt,
    reply_to: MessageId | None = None,
    attachments: tuple[ResourceAttachment, ...] = (),
    addressing: MessageAddressing = MessageAddressing.DIRECTED,
    alert: bool = False,
    code_run_id: str | None = None,
    request_flags: RequestFlags | None = None,
    delivery_targets: tuple[DirectDeliveryTarget, ...] = (),
    caused_by: MessageId | None = None,
    greets_for: GreetedActivation | None = None,
    receiving_run_id: RunId | None = None,
    expected_members: tuple[EndpointId, ...] | None = None,
) -> PostCommunicationMessage:
    """What posts one Message; a caller states what differs from a plain text."""

    return PostCommunicationMessage(
        message=PostedCommunicationMessage(
            message_id=message_id,
            channel_id=channel_id,
            sender_endpoint_id=sender,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=says)
            if isinstance(says, str)
            else says,
            attachments=attachments,
            reply_to=reply_to,
            occurred_at=at,
            # Only a Step of a released build was an origin.
            origin=None,
            addressing=addressing,
            alert=alert,
            code_run_id=code_run_id,
            request_flags=request_flags,
        ),
        delivery_targets=delivery_targets,
        caused_by=caused_by,
        greets_for=greets_for,
        receiving_run_id=receiving_run_id,
        expected_members=expected_members,
    )


def post_content(data: PostCommunicationMessage) -> JsonObject:
    """A post as Command receipts were fingerprinted: the Message's fields beside
    those of its commit."""

    return {
        **data.message.model_dump(mode="json"),
        **data.model_dump(mode="json", exclude={"message"}),
    }


__all__ = [
    "POST_MESSAGE",
    "DirectDeliveryTarget",
    "PostCommunicationMessage",
    "new_post",
    "post_content",
]
