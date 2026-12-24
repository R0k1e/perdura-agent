"""Pure projections consumed by Job Task supervision."""

from __future__ import annotations

from typing import Never

from perdura.abi.plugin.channel import (
    AgentInteractionRequest,
    ModelPermissionRequestView,
)
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    InteractionResponseContent,
    MediaMessageContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.communication.transform import (
    MESSAGE_PREVIEW_CHARS,
    project_agent_interaction_request,
)
from perdura.kernel.context.rows import MESSAGE
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.text import clip_cell
from pydantic import BaseModel

_PARENT_PREVIEW_MAX_CHARS = 512


def interaction_request_headline(request: AgentInteractionRequest) -> str:
    """What a request asks, in its author's words.

    An approval nobody titled is stated by the reasons the Agent gave for its
    permissions; a renderer that localizes states it from the permissions.
    """

    if isinstance(request, ModelPermissionRequestView):
        return request.model_id
    if request.title is not None:
        return request.title
    return "\n".join(
        permission.reason
        for permission in (
            request.permissions if isinstance(request, ApprovalRequest) else ()
        )
    )


def message_preview_text(
    message: PostedCommunicationMessage,
    *,
    communication: CommunicationState | None = None,
) -> str:
    """One bounded preview, using the answered request's title when available."""

    asked = (
        None
        if communication is None or message.reply_to is None
        else message_by_id(communication, message.reply_to)
    )
    return _preview(message, asked)


def message_preview(rows: RowReader, message: PostedCommunicationMessage) -> str:
    """One bounded preview; an answer is stated by the title of what was asked."""

    return _preview(
        message,
        None if message.reply_to is None else rows.get(MESSAGE, str(message.reply_to)),
    )


def _preview(
    message: PostedCommunicationMessage, request: PostedCommunicationMessage | None
) -> str:
    content = message.content
    if isinstance(content, TextMessageContent):
        raw = content.text
    elif isinstance(content, MediaMessageContent):
        raw = content.caption or content.media_type
    elif isinstance(content, InteractionRequestContent):
        # The Agent's own wording for what it asked, not the wire shape it asked
        # in: a serialized request cut at MESSAGE_PREVIEW_CHARS is a broken
        # JSON fragment.
        raw = interaction_request_headline(project_agent_interaction_request(content))
    elif isinstance(content, InteractionResponseContent):
        # What was answered, in the Agent's own words; the intent is a wire
        # discriminator, not something a reader asked.
        raw = (
            interaction_request_headline(
                project_agent_interaction_request(request.content)
            )
            if request is not None
            and isinstance(request.content, InteractionRequestContent)
            else ""
        )
    else:
        _require_known_content(content)
    normalized = raw.strip()
    if not normalized:
        normalized = content.kind.value
    return clip_cell(normalized, MESSAGE_PREVIEW_CHARS)


def _require_known_content(content: BaseModel) -> Never:
    raise TypeError(
        "message_preview_text: unsupported communication content; "
        f"type={type(content).__module__}.{type(content).__qualname__}"
    )
