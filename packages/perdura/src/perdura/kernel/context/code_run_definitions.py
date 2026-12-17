"""Commit code admission, exclusive claim, and terminal outcomes in the Context."""

from typing import Annotated

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    MessageMeta,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.provider import ModelCompletion
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.message_commands import (
    PostCommunicationMessage,
    decide_post_message,
)
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.policy import (
    validate_registered_context_resources,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_state import (
    SUBMIT_CODE_RUN as SUBMIT_CODE_RUN,
)
from perdura.kernel.context.code_run_state import (
    WORKSPACE_HANDOFF_SYSCALL,
    CodeRunClaim,
    CodeRunOutcome,
    CodeRunSettlement,
    CodeRunState,
    CodeRunSubmission,
    ContextInferenceOrigin,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.maintenance_history import (
    MAINTAINED_HISTORY_COMMITTED,
    apply_maintained_history,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.run.inbox_step_input import consume_message_deliveries
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, Field, JsonValue

CLAIM_CODE_RUN = CommandName("code_run.claim")
SETTLE_CODE_RUN = CommandName("code_run.settle")
RECORD_INFERENCE_REPLY = CommandName("inference.record_reply")


def code_run_settlement_command_id(claim_id: MessageId) -> CommandId:
    return derive_downstream_command_id(claim_id, SETTLE_CODE_RUN)


class RecordCodeRunTransition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    message_id: MessageId
    occurred_at: OccurredAt
    source: RuntimeMessageSource


class CodeRunSubmitted(CodeRunSubmission):
    provider_completion: Annotated[
        JsonValue, ExternalProtocolData(protocol="provider.model-completion")
    ] = None


class InferenceReplyRecorded(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_id: OperationId
    goal_revision: int = Field(ge=0)
    inference_origin: ContextInferenceOrigin | None = None
    provider_completion: Annotated[
        JsonValue, ExternalProtocolData(protocol="provider.model-completion")
    ]


class InferenceReplyAnchor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    input_message_id: MessageId
    reply_message_id: MessageId


class RecordInferenceReply(RecordCodeRunTransition):
    reply: InferenceReplyRecorded
    anchor: InferenceReplyAnchor | None = None


class SubmitCodeRun(RecordCodeRunTransition):
    submission: CodeRunSubmission
    provider_completion: Annotated[
        JsonValue, ExternalProtocolData(protocol="provider.model-completion")
    ] = None


class ClaimCodeRun(RecordCodeRunTransition):
    claim: CodeRunClaim


class SettleCodeRun(RecordCodeRunTransition):
    settlement: CodeRunSettlement


def inference_reply_input(
    state: ContextState, input_message_id: MessageId
) -> PostedCommunicationMessage | None:
    original = message_by_id(state.communication, input_message_id)
    if original is None or not isinstance(original.content, TextMessageContent):
        return None
    record = state.record
    if original.channel_id == operator_channel_id(
        record.context_id
    ) and original.sender_endpoint_id == dashboard_endpoint_id(record.context_id):
        return original
    parent = record.parent_context_id
    if (
        record.layer is AgentRole.WORKSPACE
        and parent is not None
        and original.channel_id == parent_context_channel_id(record.context_id, parent)
        and original.sender_endpoint_id == context_endpoint_id(parent)
    ):
        return original
    return None


def _require_reply_input(
    state: ContextState, message_id: MessageId
) -> PostedCommunicationMessage:
    original = inference_reply_input(state, message_id)
    if original is None:
        raise ContextCommandRefused(
            "Inference requires an owned Dashboard or Workspace handoff message"
        )
    return original


def _transition(state: ContextState, fact: BaseModel) -> CodeRunState:
    queue = state.code_runs
    if isinstance(fact, InferenceReplyRecorded):
        if (
            fact.context_id != state.record.context_id
            or state.record.lifecycle is not ContextLifecycle.OPEN
            or fact.goal_revision != queue.goal_revision.value
        ):
            raise ContextCommandRefused(
                "Inference reply requires its current open Context and goal"
            )
        return queue
    if isinstance(fact, CodeRunSubmitted):
        fact = CodeRunSubmission.model_validate(
            fact.model_dump(exclude={"provider_completion"})
        )
        if fact.context_id != state.record.context_id:
            raise ContextCommandRefused("Code submission belongs to another Context")
        if state.record.lifecycle is not ContextLifecycle.OPEN:
            raise ContextCommandRefused("Context is not open for code submissions")
        if fact.goal_revision != queue.goal_revision.value:
            raise ContextCommandRefused("Code submission belongs to a superseded goal")
        if fact.conversation_reply_to is not None:
            _require_reply_input(state, fact.conversation_reply_to)
        if fact.maintenance_input is not None:
            origin = fact.inference_origin
            if (
                origin is None
                or not is_idle_maintenance(state.run(origin.run_id).invocation)
                or fact.conversation_reply_to is not None
            ):
                raise ContextCommandRefused(
                    "Maintenance code requires its own idle execution"
                )
            apply_maintained_history(state, fact.maintenance_input)
        if any(item.code_run_id == fact.code_run_id for item in queue.pending) or any(
            item.claim.code_run_id == fact.code_run_id for item in queue.settled
        ):
            raise ContextCommandRefused("Code submission identity already exists")
        return queue.model_copy(update={"pending": (*queue.pending, fact)})
    if isinstance(fact, CodeRunClaim):
        if (
            state.record.lifecycle is not ContextLifecycle.OPEN
            or fact.context_id != state.record.context_id
            or queue.active is not None
            or not queue.pending
            or queue.pending[0].code_run_id != fact.code_run_id
            or queue.pending[0].goal_revision != fact.goal_revision
        ):
            raise ContextCommandRefused("Code claim does not match the open queue head")
        return queue.model_copy(update={"active": fact})
    if isinstance(fact, CodeRunSettlement):
        if queue.active is None or queue.active != fact.claim:
            raise ContextCommandRefused(
                "Code settlement does not match the active claim"
            )
        return queue.model_copy(
            update={
                "pending": queue.pending[1:],
                "active": None,
                "settled": (*queue.settled, fact),
            }
        )
    raise ValueError("Unknown code run fact")


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    if not isinstance(state, ContextState):
        raise ValueError("Code run reducer requires Context state")
    queue = _transition(state, message.data)
    data = message.data
    if isinstance(data, CodeRunSettlement) and data.namespace_commit is not None:
        committed = data.namespace_commit
        if (
            committed.generation.step_terminal_message_id != message.meta.id
            or committed.predecessor != state.namespace_head
            or data.claim.goal_revision != state.code_runs.goal_revision.value
            or state.code_runs.pending[0].maintenance_input is not None
        ):
            raise ContextCommandRefused(
                "CodeRun namespace must extend its current Context head at settlement"
            )
        return state.model_copy(
            update={
                "code_runs": queue,
                "namespace_head": NamespaceLineageEntry(
                    code_run_claim_id=data.claim.claim_id,
                    generation=committed.generation,
                ),
            }
        )
    state = state.model_copy(update={"code_runs": queue})
    if not isinstance(data, (CodeRunSubmitted, InferenceReplyRecorded)):
        return state
    origin = data.inference_origin
    if origin is None:
        return state
    run = state.run(origin.run_id)
    invocation = run.invocation
    communication = invocation.communication_origin
    expected_input = (
        communication.message_id
        if communication is not None
        else invocation.wake_message_id
    )
    if (
        run.phase is not RunPhase.QUEUED
        or run.step_ids
        or invocation.operation_id != origin.operation_id
        or expected_input != origin.input_message_id
        or (
            isinstance(data, InferenceReplyRecorded)
            and data.inference_id != origin.operation_id
        )
        or (
            not is_idle_maintenance(invocation)
            and not state.inbox.has_frame(origin.input_message_id)
        )
    ):
        raise ContextCommandRefused(
            "Inference result requires its exact queued execution and input"
        )
    settled = run.model_copy(
        update={
            "phase": RunPhase.SUCCEEDED,
            "transition_message_id": message.meta.id,
            "transitioned_at": message.meta.at,
            "settled_at": message.meta.at,
        }
    )
    return state.with_execution(settled).model_copy(
        update={
            "inbox": consume_message_deliveries(state.inbox, origin.input_message_id)
        }
    )


_SPECS = (
    (SUBMIT_CODE_RUN, SubmitCodeRun, "code_run.submitted", CodeRunSubmitted),
    (
        RECORD_INFERENCE_REPLY,
        RecordInferenceReply,
        "inference.reply_recorded",
        InferenceReplyRecorded,
    ),
    (CLAIM_CODE_RUN, ClaimCodeRun, "code_run.claimed", CodeRunClaim),
    (SETTLE_CODE_RUN, SettleCodeRun, "code_run.settled", CodeRunSettlement),
)


def code_run_message_definitions() -> tuple[MessageDefinition, ...]:
    return tuple(
        MessageDefinition(
            name=parse_message_name(name),
            scope=MessageScope.CONTEXT,
            payload=payload,
            schema_version=SchemaVersion(1),
            reducer=_reduce,
        )
        for _, _, name, payload in _SPECS
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    return isinstance(data, RecordCodeRunTransition) and isinstance(state, ContextState)


def _operator_reply(
    state: ContextState, command: RecordInferenceReply, anchor: InferenceReplyAnchor
) -> tuple[Message, ...]:
    owner = state.record.context_id
    original = _require_reply_input(state, anchor.input_message_id)
    completion = ModelCompletion.model_validate(command.reply.provider_completion)
    text = completion.content.strip()
    if (
        not text
        or completion.finish_reason in {"length", "content_filter", "max_messages"}
        or completion.tool_calls
        or completion.additional_calls
        or completion.malformed_call is not None
    ):
        raise ContextCommandRefused("Inference has no complete text reply to publish")
    return decide_post_message(
        PostCommunicationMessage(
            channel_id=original.channel_id,
            sender_endpoint_id=context_endpoint_id(owner),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
            attachments=(),
            message_id=anchor.reply_message_id,
            occurred_at=command.occurred_at,
            reply_to=anchor.input_message_id,
            caused_by=command.message_id,
            origin=None,
        ),
        state.communication,
        resources=state.resources,
        resource_validator=validate_registered_context_resources,
        delivery_planner=lambda command, state: (),
    )


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    if not isinstance(state, ContextState):
        raise ValueError("Code run command requires Context state")
    edits: tuple[Message, ...] = ()
    if isinstance(data, SubmitCodeRun):
        name = "code_run.submitted"
        fact = CodeRunSubmitted(
            **data.submission.model_dump(),
            provider_completion=data.provider_completion,
        )
        if data.occurred_at >= data.submission.deadline_at:
            raise ContextCommandRefused("Code submission deadline already elapsed")
    elif isinstance(data, RecordInferenceReply):
        name = "inference.reply_recorded"
        fact = data.reply
    elif isinstance(data, ClaimCodeRun):
        name = "code_run.claimed"
        fact = data.claim
        if fact.claim_id != data.message_id:
            raise ContextCommandRefused(
                "Claim identity must match its committed message"
            )
    elif isinstance(data, SettleCodeRun):
        name = "code_run.settled"
        head = next(iter(state.code_runs.pending), None)
        anchor = (
            head.conversation_reply_to
            if head is not None and head.inference_origin is not None
            else None
        )
        if (
            anchor is not None
            and data.settlement.outcome is CodeRunOutcome.SUCCEEDED
            and data.settlement.result is None
            and data.settlement.value_excerpt is None
            and state.record.layer is AgentRole.PERSONAL
        ):
            latest = next(
                (
                    operation
                    for operation in reversed(
                        state.operations.of_code_run(data.settlement.claim.claim_id)
                    )
                    if operation.request.name != TOOL_OUTCOME_SYSCALL
                ),
                None,
            )
            if (
                latest is not None
                and latest.request.name
                in {WORKSPACE_HANDOFF_SYSCALL, ContextHostOperation.SEND}
                and latest.outcome is OperationOutcome.SUCCEEDED
            ):
                # The target Workspace will reply on the durable handoff.
                # Its dispatch receipt is not an answer to the user.
                anchor = None
        edit = data.settlement.maintenance_output
        fact = data.settlement.model_copy(
            update={"conversation_reply_to": anchor, "maintenance_output": None}
        )
        committed = fact.namespace_commit
        if committed is not None and (
            committed.predecessor != state.namespace_head
            or data.settlement.claim.goal_revision
            != state.code_runs.goal_revision.value
            or state.record.lifecycle is not ContextLifecycle.OPEN
        ):
            fact = CodeRunSettlement(
                claim=fact.claim,
                outcome=CodeRunOutcome.CANCELLED,
                conversation_reply_to=anchor,
                detail="The Context changed before its CodeRun namespace could commit",
            )
        if edit is not None:
            planned = None if head is None else head.maintenance_input
            try:
                if (
                    planned is None
                    or not planned.accepts_output(edit)
                    or fact.outcome is not CodeRunOutcome.SUCCEEDED
                ):
                    raise ContextCommandRefused(
                        "Maintenance output must match its claimed input"
                    )
                if fact.claim.goal_revision != state.code_runs.goal_revision.value:
                    raise ContextCommandRefused(
                        "Maintenance belongs to a superseded goal"
                    )
                apply_maintained_history(state, edit)
            except ContextCommandRefused as error:
                fact = fact.model_copy(
                    update={"outcome": CodeRunOutcome.FAILED, "detail": str(error)}
                )
            else:
                edits = (
                    Message(
                        meta=MessageMeta(
                            id=derive_message_id(CommandId(str(data.message_id)), 1),
                            name=MAINTAINED_HISTORY_COMMITTED,
                            at=data.occurred_at,
                            source=data.source,
                            caused_by=data.message_id,
                        ),
                        data=edit,
                    ),
                )
    else:
        raise ValueError("Unknown code run command")
    replies = (
        _operator_reply(state, data, data.anchor)
        if isinstance(data, RecordInferenceReply) and data.anchor is not None
        else ()
    )
    message = Message(
        meta=MessageMeta(
            id=data.message_id,
            name=parse_message_name(name),
            at=data.occurred_at,
            source=data.source,
        ),
        data=fact,
    )
    _reduce(state, message)
    return (message, *replies, *edits)


def code_run_command_definitions() -> tuple[CommandDefinition, ...]:
    return tuple(
        CommandDefinition(
            name=command,
            actor_scope=ActorScope.CONTEXT,
            input_model=model,
            fingerprint_projector=default_fingerprint_projector(model),
            authorizer=_authorize,
            decision=_decide,
            emitted_message_names=(
                (parse_message_name(name), MESSAGE_POSTED)
                if command == RECORD_INFERENCE_REPLY
                else (parse_message_name(name), MAINTAINED_HISTORY_COMMITTED)
                if command == SETTLE_CODE_RUN
                else (parse_message_name(name),)
            ),
        )
        for command, model, name, _ in _SPECS
    )
