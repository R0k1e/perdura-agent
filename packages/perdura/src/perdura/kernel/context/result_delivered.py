"""Tell Personal that a workspace it opened delivered a result.

A workspace delivers a result by completing a WorkItem with files. The goal
outcome reaches Personal through its `workspace.open` readiness; a delivered
result is a separate fact, and the workspace may keep working after it. This
notice names that result to Personal, in the execution that opened the
workspace, as the readiness does.
"""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    require_closed_frozen_model_instance,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentViewContext,
    AgentVisibleMessageProjection,
)
from perdura.abi.notice.message_visibility import (
    MessageVisibility,
    OwnRunAudience,
    WakeAlways,
)
from perdura.abi.tool.documentation_snapshot import render_next_call_guide
from perdura.kernel.context.aggregate_reduction import reduce_context_observation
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
    OperationId,
    RunId,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field

CONTEXT_RESULT_DELIVERED = parse_message_name("context.result_delivered")
RECORD_CONTEXT_RESULT_DELIVERED = CommandName("context.record_result_delivered")


class DeliveredResultFile(BaseModel):
    """One delivered file, by the id `AgentHandle.fetch` takes."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)


class ContextResultDelivered(BaseModel):
    """A result the workspace `context_id` delivered, told to its opener."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    operation_id: OperationId
    owner_run_id: RunId
    title: str | None
    files: tuple[DeliveredResultFile, ...] = Field(min_length=1)


class RecordContextResultDelivered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    delivered: ContextResultDelivered
    message_id: MessageId
    occurred_at: OccurredAt


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    return (
        isinstance(data, RecordContextResultDelivered)
        and isinstance(state, ContextState)
        and data.context_id == state.record.context_id
    )


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    command = require_closed_frozen_model_instance(
        data,
        model_type=RecordContextResultDelivered,
        location="context.result_delivered.command",
    )
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="context.result_delivered.state"
    )
    delivered = command.delivered
    operation = context.operations.require(delivered.operation_id)
    if operation.run_id != delivered.owner_run_id:
        raise ValueError(
            "A delivered result is told to the execution that opened the workspace"
        )
    return (
        Message(
            meta=MessageMeta(
                id=command.message_id,
                name=CONTEXT_RESULT_DELIVERED,
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    component_id=RuntimeComponentId("context-result-delivery"),
                    content_authority=MessageAuthority.RUNTIME,
                ),
                at=command.occurred_at,
            ),
            data=delivered,
        ),
    )


def result_delivered_message_definition() -> MessageDefinition:
    return MessageDefinition(
        name=CONTEXT_RESULT_DELIVERED,
        scope=MessageScope.CONTEXT,
        payload=ContextResultDelivered,
        schema_version=SchemaVersion(1),
        reducer=reduce_context_observation,
    )


def result_delivered_command_definition() -> CommandDefinition:
    return CommandDefinition(
        name=RECORD_CONTEXT_RESULT_DELIVERED,
        actor_scope=ActorScope.CONTEXT,
        input_model=RecordContextResultDelivered,
        fingerprint_projector=default_fingerprint_projector(
            RecordContextResultDelivered
        ),
        authorizer=_authorize,
        decision=_decide,
        emitted_message_names=(CONTEXT_RESULT_DELIVERED,),
    )


RESULT_DELIVERED_VISIBILITY = MessageVisibility(
    audience=OwnRunAudience(field="owner_run_id"),
    wake=WakeAlways(),
)


class _VisibleResultDelivered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    handle: str | None = None
    handle_type: str
    title: str | None
    files: tuple[DeliveredResultFile, ...]


def _payload(message: Message, location: str) -> ContextResultDelivered:
    return require_closed_frozen_model_instance(
        message.data, model_type=ContextResultDelivered, location=location
    )


def _handle_name(
    payload: ContextResultDelivered, context: AgentViewContext
) -> str | None:
    """The public path of the workspace's AgentHandle, when one is bound."""

    return next(
        (
            name.public_path
            for name in context.handle_names
            if name.handle_type == "AgentHandle"
            and name.identity_value("context_id") == str(payload.context_id)
        ),
        None,
    )


class ResultDeliveredPresentation:
    def __call__(
        self, message: Message, context: AgentViewContext
    ) -> AgentVisibleMessageProjection:
        payload = _payload(message, "context.result_delivered.projection")
        projection = _VisibleResultDelivered(
            handle=_handle_name(payload, context),
            handle_type="AgentHandle",
            title=payload.title,
            files=payload.files,
        )
        # An unbound Handle or an untitled result states nothing for it.
        return AgentVisibleMessageProjection(
            data=projection.model_dump(mode="json", exclude_none=True)
        )


def result_delivered_guide(
    message: Message, context: AgentViewContext
) -> tuple[str, ...]:
    """Name the call that copies a delivered file, when the Handle is bound."""

    payload = _payload(message, "context.result_delivered.guide")
    if _handle_name(payload, context) is None:
        return ()
    return render_next_call_guide(
        context.tool_docs_snapshot,
        "AgentHandle.fetch",
        "Copy a delivered file into your own files.",
        name_only=True,
    )


__all__ = [
    "CONTEXT_RESULT_DELIVERED",
    "RECORD_CONTEXT_RESULT_DELIVERED",
    "RESULT_DELIVERED_VISIBILITY",
    "ContextResultDelivered",
    "DeliveredResultFile",
    "RecordContextResultDelivered",
    "ResultDeliveredPresentation",
    "result_delivered_command_definition",
    "result_delivered_guide",
    "result_delivered_message_definition",
]
