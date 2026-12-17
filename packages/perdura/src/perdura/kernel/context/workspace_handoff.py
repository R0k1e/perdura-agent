"""An anchored request posted into an owned Workspace's parent channel."""

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import (
    ContextHostOperation,
    ContextSendRequest,
)
from perdura.abi.notice.message import Message, MessageMeta, RuntimeMessageSource
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.communication.message_commands import (
    PostCommunicationMessage,
    decide_post_message,
)
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.policy import validate_registered_context_resources
from perdura.kernel.context.code_run_state import (
    WORKSPACE_HANDOFF_SYSCALL,
    WorkspaceHandoffArguments,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

POST_WORKSPACE_HANDOFF = CommandName("workspace.post_handoff")
WORKSPACE_HANDOFF = parse_message_name("workspace.handoff")


class WorkspaceHandoff(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    personal_context_id: ContextId
    workspace_context_id: ContextId
    dashboard_request_id: MessageId
    workspace_message_id: MessageId


class PostWorkspaceHandoff(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    handoff: WorkspaceHandoff
    instruction: str = Field(min_length=1)
    attachments: tuple[ResourceAttachment, ...] = Field(
        default=(), exclude_if=lambda value: not value
    )
    occurred_at: OccurredAt
    source: RuntimeMessageSource
    message_id: MessageId


def code_sent_handoff(
    state: ContextState, claim_id: MessageId, anchor: MessageId
) -> WorkspaceHandoffArguments | None:
    """Find the exact successful outgoing handoff of this CodeRun."""
    for sent in state.operations.of_code_run(claim_id):
        if sent.result is None:
            continue
        value = sent.result.value
        if sent.request.name == WORKSPACE_HANDOFF_SYSCALL and value == anchor:
            return WorkspaceHandoffArguments.model_validate(sent.request.arguments)
        if (
            sent.request.name == ContextHostOperation.SEND
            and isinstance(value, dict)
            and value.get("message_id") == anchor
        ):
            request = ContextSendRequest.model_validate(sent.request.arguments)
            return WorkspaceHandoffArguments(
                workspace_context_id=request.context_id, instruction=request.message
            )
    return None


def _authorizes(data: BaseModel, state: BaseModel) -> bool:
    if not isinstance(data, PostWorkspaceHandoff) or not isinstance(
        state, ContextState
    ):
        return False
    record = state.record
    return (
        record.lifecycle is ContextLifecycle.OPEN
        and record.layer is AgentRole.WORKSPACE
        and record.context_id == data.handoff.workspace_context_id
        and record.parent_context_id == data.handoff.personal_context_id
    )


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    if not isinstance(data, PostWorkspaceHandoff) or not isinstance(
        state, ContextState
    ):
        raise ValueError("Expected a Workspace handoff command")
    if not _authorizes(data, state):
        raise ContextCommandRefused(
            "Handoff requires the Personal Context's own Workspace"
        )
    handoff = data.handoff
    fact = Message(
        meta=MessageMeta(
            id=data.message_id,
            name=WORKSPACE_HANDOFF,
            at=data.occurred_at,
            source=data.source,
        ),
        data=handoff,
    )
    posts = decide_post_message(
        PostCommunicationMessage(
            channel_id=parent_context_channel_id(
                handoff.workspace_context_id, handoff.personal_context_id
            ),
            sender_endpoint_id=context_endpoint_id(handoff.personal_context_id),
            content=TextMessageContent(
                kind=MessageContentKind.TEXT, text=data.instruction
            ),
            attachments=data.attachments,
            message_id=handoff.workspace_message_id,
            occurred_at=data.occurred_at,
            caused_by=data.message_id,
            reply_to=None,
            origin=None,
        ),
        state.communication,
        resources=state.resources,
        resource_validator=validate_registered_context_resources,
        delivery_planner=lambda command, state: (),
    )
    return (fact, *posts)


def workspace_handoff_command() -> CommandDefinition:
    return CommandDefinition(
        name=POST_WORKSPACE_HANDOFF,
        actor_scope=ActorScope.CONTEXT,
        input_model=PostWorkspaceHandoff,
        fingerprint_projector=default_fingerprint_projector(PostWorkspaceHandoff),
        authorizer=_authorizes,
        decision=_decide,
        emitted_message_names=(WORKSPACE_HANDOFF, MESSAGE_POSTED),
    )


def _retain_handoff(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def workspace_handoff_message() -> MessageDefinition:
    return MessageDefinition(
        name=WORKSPACE_HANDOFF,
        scope=MessageScope.CONTEXT,
        payload=WorkspaceHandoff,
        schema_version=SchemaVersion(1),
        reducer=_retain_handoff,
    )
