from __future__ import annotations

from perdura.abi.notice.message import (
    EndpointMessageSource,
    Message,
    MessageMeta,
    MessageSourceKind,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED, AgentViewContext
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.communication.messages import (
    MessagePosted,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.transform import CommunicationMessagePresentation
from perdura.primitive.identities import ChannelId, MessageId, OccurredAt


def test_communication_projection_contains_only_agent_action_data() -> None:
    endpoint = context_endpoint_id("task-1")
    message = Message(
        meta=MessageMeta(
            id=MessageId("message-1"),
            name=MESSAGE_POSTED,
            source=EndpointMessageSource(
                kind=MessageSourceKind.ENDPOINT,
                endpoint_id=endpoint,
            ),
            at=OccurredAt(1.0),
        ),
        data=MessagePosted(
            origin=None,
            channel_id=ChannelId("channel-1"),
            sender_endpoint_id=endpoint,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
            attachments=(),
        ),
    )

    visible = CommunicationMessagePresentation()(message, AgentViewContext())

    assert visible.model_dump(mode="json") == {
        "data": {
            "content": {"kind": "text", "text": "hello"},
            "attachments": [],
            "parent_preview": None,
        },
        "media": [],
    }
