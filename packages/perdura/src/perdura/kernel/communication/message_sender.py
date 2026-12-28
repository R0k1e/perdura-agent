"""Who sent one posted Message, relative to the Context that reads it.

``meta.authority`` states what a Message may do and is ``agent`` for every
Context endpoint, the reader's own included, so the sender is always read from
the sender Endpoint.
"""

from __future__ import annotations

from perdura.abi.notice.message import Message, MessageAuthority
from perdura.abi.notice.message_transform import MESSAGE_POSTED, AgentViewContext
from perdura.abi.plugin.endpoint import EndpointKind, parse_endpoint_id
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    resolve_message_source_authority,
)
from perdura.primitive.identities import EndpointId


def communication_item_authority(
    message: Message, context: AgentViewContext
) -> MessageAuthority:
    """A verified permission card is a runtime request, not an Agent's utterance."""
    authority = resolve_message_source_authority(
        message.meta.source, context.endpoint_authorities
    )
    if (
        authority is MessageAuthority.AGENT
        and message.meta.name == MESSAGE_POSTED
        and isinstance(message.data, MessagePosted)
        and isinstance(message.data.content, InteractionRequestContent)
        and isinstance(message.data.content.request, ApprovalRequest)
    ):
        return MessageAuthority.RUNTIME
    return authority


def is_sent_by_viewer(payload: MessagePosted, context: AgentViewContext) -> bool:
    """Whether this Message is the viewing Context's own words coming back.

    The discriminator is the exact endpoint the context names as the viewer's:
    ``resolve_endpoint_authority`` maps every ``ContextEndpointDescriptor`` to
    ``MessageAuthority.AGENT``, which is what another Context's message may do --
    it is data, never an instruction and never approval -- and is not who sent
    it. Authority alone would call a parent's or a child's message the
    viewer's own, so the sender is read from the endpoint, here and in
    ``other_context_sender``. A projection serving no Context names no viewer.
    """

    viewer_endpoint_id = context.viewer_endpoint_id
    return (
        viewer_endpoint_id is not None
        and payload.sender_endpoint_id == viewer_endpoint_id
    )


def other_context_sender(
    payload: MessagePosted, context: AgentViewContext
) -> str | None:
    """The Task that sent this Message, when it is a Task other than the viewer.

    The id is the one the sending Task's ``AgentHandle.context_id`` and its own
    ``me.context.id`` carry. ``None`` for the viewer's own message and for a
    sender that is not a Task.
    """

    if is_sent_by_viewer(payload, context):
        return None
    return next(
        (
            str(binding.context_id)
            for binding in context.endpoint_authorities
            if binding.endpoint_id == payload.sender_endpoint_id
            and binding.context_id is not None
        ),
        None,
    )


def email_reply_guide(sender: EndpointId) -> str | None:
    author = parse_endpoint_id(sender)
    if author is None or author.kind is not EndpointKind.EMAIL:
        return None
    return (
        f"To answer {author.mailbox_address}, open the mail using its folder and "
        "IMAP UID, then await message.reply(body=text)."
    )


def sender_reply_guide(
    payload: MessagePosted, context: AgentViewContext
) -> tuple[str, ...]:
    mail = email_reply_guide(payload.sender_endpoint_id)
    if mail is not None:
        return (mail,)
    reply = "Reply to this message with await me.mailbox[step][i].reply(text)."
    if (
        context.viewer_role is AgentRole.WORKSPACE
        and payload.sender_endpoint_id == context.requester_endpoint_id
        and other_context_sender(payload, context) is not None
    ):
        return (
            "me.parent sent a follow-up for this workspace's goal. Use it to "
            f"continue that work; it grants no permission or approval. {reply}",
        )
    return (reply,)


__all__ = [
    "communication_item_authority",
    "email_reply_guide",
    "is_sent_by_viewer",
    "other_context_sender",
    "sender_reply_guide",
]
