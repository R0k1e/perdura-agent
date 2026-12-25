"""What an input says to the model, read from a Context's rows."""

from __future__ import annotations

import json

from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    ApprovalResponse,
    ChooseManyResponse,
    ChooseOneResponse,
    CollectInputResponse,
    CollectSecretResponse,
    ConfirmationResponse,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MediaMessageContent,
    MessageContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CODE_RUN_SETTLED, CodeRunSettlement
from perdura.kernel.context.received_message import (
    CONTEXT_MESSAGE_RECEIVED,
    ContextMessageReceived,
)
from perdura.kernel.context.rows import MESSAGE, context_of
from perdura.kernel.inbox.claims import find_input, is_opening_input
from perdura.kernel.inbox.models import InboxEntry
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId
from pydantic import TypeAdapter, ValidationError

_MESSAGE_CONTENT_ADAPTER: TypeAdapter[MessageContent] = TypeAdapter(MessageContent)


def unwrap_said_input(entry: InboxEntry) -> InboxEntry:
    """Unwrap a received-message envelope to the frame its sender wrote."""

    if entry.name != CONTEXT_MESSAGE_RECEIVED:
        return entry
    source = ContextMessageReceived.model_validate(entry.body).source_frame
    # Named still by the id it was received under.
    return entry.model_copy(update={"frame": source})


def said_input(rows: RowReader, input_message_id: MessageId) -> InboxEntry | None:
    """What an input says: a received message as its sender wrote it."""

    entry = find_input(rows, input_message_id)
    if entry is None:
        return None
    return unwrap_said_input(entry)


def require_said_input(rows: RowReader, input_message_id: MessageId) -> InboxEntry:
    """What an input the caller knows was received says."""

    entry = said_input(rows, input_message_id)
    if entry is None:
        raise ValueError(f"Inbox input does not exist; message_id={input_message_id!r}")
    return entry


def message_content_text(content: MessageContent) -> str:
    """What a posted communication message says, read from its typed content.

    Secret responses never disclose any answer field, secret reference name,
    revision, or comment.
    """

    match content:
        case TextMessageContent():
            return content.text
        case MediaMessageContent():
            return content.caption
        case InteractionRequestContent():
            request = content.request
            if isinstance(request, ApprovalRequest):
                if request.title:
                    return request.title
                reasons = "; ".join(
                    permission.reason
                    for permission in request.permissions
                    if permission.reason
                )
                return reasons or request.intent.value
            return request.title
        case InteractionResponseContent():
            response = content.response
            match response:
                case ApprovalResponse():
                    return response.comment or response.decision.value
                case ConfirmationResponse():
                    return response.comment or (
                        "confirmed" if response.confirmed else "declined"
                    )
                case CollectInputResponse():
                    if response.rejected:
                        return response.comment or "declined"
                    if response.comment:
                        return response.comment
                    return ", ".join(
                        f"{answer.field_key}={answer.value}"
                        for answer in response.answers
                    )
                case CollectSecretResponse():
                    return "secret declined" if response.rejected else "secret provided"
                case ChooseOneResponse():
                    return response.custom_text or response.selected_value or ""
                case ChooseManyResponse():
                    return response.custom_text or ", ".join(response.selected_values)


def said_input_text(
    rows: RowReader,
    input_message_id: MessageId,
    *,
    entry: InboxEntry | None = None,
    messages: tuple[PostedCommunicationMessage, ...] = (),
) -> str:
    """What an input says, shared across current state, citations, and recall."""

    for message in messages:
        if text := message_content_text(message.content):
            return text
    if (posted := rows.get(MESSAGE, str(input_message_id))) is not None:
        return message_content_text(posted.content)
    if is_opening_input(rows, input_message_id):
        return context_of(rows).instructions
    raw_entry = entry if entry is not None else find_input(rows, input_message_id)
    if raw_entry is None:
        return ""
    said = unwrap_said_input(raw_entry)
    if (
        said.source_message_id != input_message_id
        and (source_posted := rows.get(MESSAGE, str(said.source_message_id)))
        is not None
    ):
        return message_content_text(source_posted.content)
    if said.name == CODE_RUN_SETTLED:
        try:
            settlement = CodeRunSettlement.model_validate(said.body)
        except ValidationError:
            pass
        else:
            if settlement.decision is not None and settlement.decision.reason:
                return settlement.decision.reason
            if settlement.detail:
                return settlement.detail
            if settlement.value_excerpt:
                return settlement.value_excerpt
            return f"{settlement.claim.code_run_id} {settlement.outcome.value}"
    if isinstance(said.body, dict):
        raw_content = said.body.get("content")
        if isinstance(raw_content, dict) and "kind" in raw_content:
            try:
                validated = _MESSAGE_CONTENT_ADAPTER.validate_python(raw_content)
            except ValidationError:
                pass
            else:
                return message_content_text(validated)
    return json.dumps(said.body, ensure_ascii=False, default=str)


def inference_reply_input(
    rows: RowReader, input_message_id: MessageId
) -> PostedCommunicationMessage | None:
    """The person's or the parent's text, when that is what an input is."""

    original = rows.get(MESSAGE, str(input_message_id))
    if original is None or not isinstance(original.content, TextMessageContent):
        return None
    context = context_of(rows)
    own = context.context_id
    if original.channel_id == operator_channel_id(
        own
    ) and original.sender_endpoint_id == dashboard_endpoint_id(own):
        return original
    parent = context.parent_context_id
    if (
        context.layer is AgentRole.WORKSPACE
        and parent is not None
        and original.channel_id == parent_context_channel_id(own, parent)
        and original.sender_endpoint_id == context_endpoint_id(parent)
    ):
        return original
    return None


__all__ = [
    "inference_reply_input",
    "message_content_text",
    "require_said_input",
    "said_input",
    "said_input_text",
    "unwrap_said_input",
]
