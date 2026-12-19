from perdura.abi.plugin.channel import CommunicationOrigin
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.communication.transform import CommunicationParentPreview
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_projection import parent_previews
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
    StepId,
)


def test_run_projection_builds_parent_previews_from_canonical_messages() -> None:
    context_id = ContextId("context-1")
    source = CommunicationOrigin(
        context_id=context_id,
        run_id=RunId("source-run"),
        step_id=StepId("source-step"),
    )
    parent = PostedCommunicationMessage(
        message_id=MessageId("parent"),
        channel_id=ChannelId("channel-1"),
        sender_endpoint_id=context_endpoint_id("other"),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="parent text"),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(1.0),
        origin=source,
    )
    reply = PostedCommunicationMessage(
        message_id=MessageId("reply"),
        channel_id=parent.channel_id,
        sender_endpoint_id=context_endpoint_id("other"),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="reply text"),
        attachments=(
            ResourceAttachment(resource_id=ResourceId("resource-1"), name="report.txt"),
        ),
        reply_to=parent.message_id,
        occurred_at=OccurredAt(2.0),
        origin=source,
    )
    state = ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Context",
            instructions="Read a parent preview from a Run's communication input.",
            opened_message_id=MessageId("opened"),
        ),
        communication=CommunicationState(messages=(parent, reply)),
    )

    previews = parent_previews(state, (reply,))

    assert previews == (
        CommunicationParentPreview(
            parent_message_id=parent.message_id,
            text="parent text",
        ),
    )
