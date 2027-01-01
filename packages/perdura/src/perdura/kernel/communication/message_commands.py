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
    UnreachedAuthor,
)
from perdura.kernel.delivery.models import GreetedActivation
from perdura.primitive.identities import (
    ChannelId,
    CommandName,
    EndpointId,
    MessageId,
    OccurredAt,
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
    # The activation of an IM account this Message greets the person for.
    greets_for: GreetedActivation | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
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
    greets_for: GreetedActivation | None = None,
    expected_members: tuple[EndpointId, ...] | None = None,
) -> PostCommunicationMessage:
    """What posts one Message written in Perdura: a reply reaches its author.

    A caller states what differs from a plain text. A Message from outside is an
    `arrived_post`.
    """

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
        greets_for=greets_for,
        expected_members=expected_members,
    )


def arrived_post(
    message_id: MessageId,
    *,
    channel_id: ChannelId,
    sender: EndpointId,
    says: str | MessageContent,
    at: OccurredAt,
    unreached_author: UnreachedAuthor | None,
    reply_to: MessageId | None = None,
    attachments: tuple[ResourceAttachment, ...] = (),
    addressing: MessageAddressing = MessageAddressing.DIRECTED,
) -> PostCommunicationMessage:
    """What posts one Message from outside.

    Whoever takes it in states whether a reply posted beside it reaches its
    author, which is None, or names the author and any other way to them.
    """

    post = new_post(
        message_id,
        channel_id=channel_id,
        sender=sender,
        says=says,
        at=at,
        reply_to=reply_to,
        attachments=attachments,
        addressing=addressing,
    )
    message = post.message.model_copy(update={"unreached_author": unreached_author})
    return post.model_copy(update={"message": message})


def post_content(data: PostCommunicationMessage) -> JsonObject:
    """A post as Command receipts were fingerprinted: the Message's fields beside
    those of its commit, two of which no post states any more."""

    return {
        "caused_by": None,
        "receiving_run_id": None,
        **data.message.model_dump(mode="json"),
        **data.model_dump(mode="json", exclude={"message"}),
    }


__all__ = [
    "POST_MESSAGE",
    "DirectDeliveryTarget",
    "PostCommunicationMessage",
    "arrived_post",
    "new_post",
    "post_content",
]
