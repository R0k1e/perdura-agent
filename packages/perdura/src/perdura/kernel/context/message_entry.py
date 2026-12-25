"""A Message as the model reads it in its context, and how its entry is stored.

A Message never changes, so an entry the Agent did not rewrite is stored as the
Message it shows, and its text is made again from the Message's row.
"""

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
    ContextSegment,
    MessageEntry,
    StoredContextEntry,
    context_entry_id,
)
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.rows import MESSAGE, context_of
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.endpoint_identity import CONTEXT_ENDPOINT_ROOT
from perdura.primitive.identities import EndpointId

_KIND = "message"


def attachment_expression(attachment: ResourceAttachment) -> str:
    """The path of one attached file, as the Agent's code writes it."""

    path = attachment_relative_path(str(attachment.resource_id), attachment.name)
    return f"me.agentdir / {path!r}"


def message_entry(
    context: ContextMetadata, posted: PostedCommunicationMessage
) -> ContextEntry:
    """A Message as the model reads it in its context."""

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
    return ContextEntry(
        id=context_entry_id("tail", _KIND, str(posted.message_id)),
        kind=_KIND,
        text=f"{head}:\n{body}",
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
    """What the tail keeps of a Message; one the model could not read is refused."""

    shown = message_entry(context, posted)
    return MessageEntry(
        id=shown.id, message_id=posted.message_id, chars=len(shown.text)
    )


def stored_entry(
    rows: RowReader, segment: ContextSegment, order: int, entry: ContextEntry
) -> StoredContextEntry:
    """An entry in its place: one that shows a Message as it is only names it."""

    held: ContextEntry | MessageEntry = entry
    if entry.kind == _KIND and len(entry.sources) == 1:
        posted = rows.get(MESSAGE, entry.sources[0])
        if posted is not None and entry == message_entry(
            context_of(rows), posted
        ).model_copy(update={"version": entry.version}):
            held = MessageEntry(
                id=entry.id,
                message_id=posted.message_id,
                chars=len(entry.text),
                version=entry.version,
            )
    return StoredContextEntry(segment=segment, order=order, entry=held)


def shown_entry(rows: RowReader, held: StoredContextEntry) -> ContextEntry:
    """A stored entry with its text."""

    entry = held.entry
    if isinstance(entry, ContextEntry):
        return entry
    posted = rows.get(MESSAGE, str(entry.message_id))
    if posted is None:
        raise ValueError(
            "A context entry names a Message this Context does not hold; "
            f"message_id={entry.message_id!r}"
        )
    return message_entry(context_of(rows), posted).model_copy(
        update={"version": entry.version}
    )


__all__ = [
    "attachment_expression",
    "message_entry",
    "message_reference",
    "shown_entry",
    "stored_entry",
]
