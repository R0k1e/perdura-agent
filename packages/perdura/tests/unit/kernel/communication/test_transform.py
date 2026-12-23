from __future__ import annotations

from dataclasses import dataclass

from helpers.context_execution import responsible_descriptor
from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageMeta,
    MessageSourceKind,
)
from perdura.abi.notice.message_transform import (
    MESSAGE_POSTED,
    AgentViewContext,
    EndpointAuthorityBinding,
)
from perdura.abi.plugin.endpoint import (
    context_endpoint_id,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.visible_handles import ChannelHandle
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    MessageContent,
    MessageContentKind,
    TextMessageContent,
    resolve_endpoint_authority,
)
from perdura.kernel.communication.transform import (
    AuthorizedCommunicationProjection,
    CommunicationParentPreview,
    expand_attachment_paths,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
)


def _message(
    message_id: str,
    content: MessageContent,
    *,
    reply_to: str | None = None,
    channel_id: str = "channel-1",
    sender_context_id: str = "context-1",
    attachments: tuple[ResourceAttachment, ...] = (),
) -> Message:
    sender = context_endpoint_id(sender_context_id)
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT,
                endpoint_id=sender,
            ),
            at=OccurredAt(1.0),
            reply_to=MessageId(reply_to) if reply_to is not None else None,
        ),
        data=MessagePosted(
            origin=None,
            channel_id=ChannelId(channel_id),
            sender_endpoint_id=sender,
            content=content,
            attachments=attachments,
        ),
    )


@dataclass(frozen=True)
class _Resolver:
    preview: CommunicationParentPreview

    def __call__(
        self,
        message: Message,
        payload: MessagePosted,
        context: AgentViewContext,
    ) -> AuthorizedCommunicationProjection:
        del context
        return AuthorizedCommunicationProjection(
            message_id=message.meta.id,
            channel_id=payload.channel_id,
            parent_message_id=message.meta.reply_to,
            parent_preview=self.preview if message.meta.reply_to is not None else None,
            attachments=payload.attachments,
        )


def _reply_route_snapshot() -> ToolDocsSnapshot:
    return ToolDocsSnapshot(handle_specs=(ChannelHandle.contract,))


def _context_authorities() -> tuple[EndpointAuthorityBinding, ...]:
    return tuple(
        EndpointAuthorityBinding(
            endpoint_id=context_endpoint_id(context_id),
            authority=resolve_endpoint_authority(responsible_descriptor(context_id)),
            context_id=context_id,
        )
        for context_id in (ContextId("context-1"), ContextId("context-2"))
    )


def _viewer_context(
    viewer_context_id: str | None,
    *,
    tool_docs_snapshot: ToolDocsSnapshot | None = None,
) -> AgentViewContext:
    return AgentViewContext(
        viewer_endpoint_id=(
            context_endpoint_id(viewer_context_id)
            if viewer_context_id is not None
            else None
        ),
        tool_docs_snapshot=tool_docs_snapshot,
        endpoint_authorities=_context_authorities(),
    )


def _posted(message_id: str, *, sender_context_id: str) -> Message:
    return _message(
        message_id,
        TextMessageContent(kind=MessageContentKind.TEXT, text="the report"),
        sender_context_id=sender_context_id,
    )


_LONG_PARENT_TEXT = (
    "Please check the status of flight CA1234, then use those details to "
    "prepare a booking request for John Doe in economy. After that, get the "
    "weather for Paris and look up the USD to EUR exchange rate."
)


def test_a_stored_attachment_suffix_renders_at_the_task_private_root() -> None:
    data = {
        "statements": [{"contributor_id": "declared-inputs", "subjects_not_listed": 0}],
        "attachments": [{"name": "content", "path": "attachments/input-1/content"}],
    }
    expanded = expand_attachment_paths(data, private_root="/recovered")
    assert expanded["attachments"] == [
        {"name": "content", "path": "/recovered/attachments/input-1/content"}
    ]
    assert expanded["statements"] == data["statements"]
