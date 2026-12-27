"""A Message as the model reads it in its context."""

from __future__ import annotations

import json

from perdura.abi.execution.workdir import attachment_relative_path
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.models import (
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.context_sections import (
    ContextEntry,
    MessageEntry,
    context_entry_id,
)
from perdura.kernel.context.entry_text import entry_showing
from perdura.kernel.context.models import ContextMetadata
from perdura.primitive.endpoint_identity import CONTEXT_ENDPOINT_ROOT
from perdura.primitive.identities import EndpointId, MessageId

_KIND = "message"


def attachment_expression(attachment: ResourceAttachment) -> str:
    """The path of one attached file, as the Agent's code writes it."""

    path = attachment_relative_path(str(attachment.resource_id), attachment.name)
    return f"me.agentdir / {path!r}"


def said_parts(
    context: ContextMetadata, posted: PostedCommunicationMessage
) -> tuple[str, str]:
    """Who said a Message and where, and the whole of what it says."""

    content = posted.content
    body = (
        content.text
        if isinstance(content, TextMessageContent)
        else json.dumps(content.model_dump(mode="json"), ensure_ascii=False)
    )
    head = f"{posted.message_id} from {_sender(context, posted.sender_endpoint_id)}"
    if posted.channel_id != operator_channel_id(context.context_id):
        # The Context's own conversation is the rule; its channel id, which
        # the input names, is not repeated on every message.
        head += f" in {posted.channel_id}"
    if posted.reply_to is not None:
        head += f", replying to {posted.reply_to}"
    if posted.attachments:
        head += ", attached " + ", ".join(
            attachment_expression(item) for item in posted.attachments
        )
    return f"{head}:\n", body


def message_entry_id(message_id: MessageId) -> str:
    return context_entry_id("tail", _KIND, str(message_id))


def message_entry(
    context: ContextMetadata, posted: PostedCommunicationMessage
) -> ContextEntry:
    """A Message as the model reads it in its context."""

    return entry_showing(
        message_entry_id(posted.message_id),
        _KIND,
        *said_parts(context, posted),
        sources=(str(posted.message_id),),
    )


def _sender(context: ContextMetadata, sender: EndpointId) -> str:
    if sender == context_endpoint_id(context.context_id):
        return "you"
    if sender == dashboard_endpoint_id(context.context_id):
        return "the person"
    parent = context.parent_context_id
    if parent is not None and sender == context_endpoint_id(parent):
        return "parent"
    # Another Agent is named by its Context id, which me.get resolves.
    return str(sender).removeprefix(CONTEXT_ENDPOINT_ROOT)


def message_reference(
    context: ContextMetadata, posted: PostedCommunicationMessage
) -> MessageEntry:
    """What the tail keeps of a Message, whose row holds it."""

    shown = message_entry(context, posted)
    return MessageEntry(
        id=shown.id, message_id=posted.message_id, chars=len(shown.text)
    )


__all__ = [
    "attachment_expression",
    "message_entry",
    "message_entry_id",
    "message_reference",
    "said_parts",
]
