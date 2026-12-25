"""Commit code admission, exclusive claim, and terminal outcomes in the Context."""

from typing import Annotated, Self

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.file_read_capture import FILE_READ_OPERATION
from perdura.abi.execution.run_inbox_delivery import InputClaim, InputClaimKind
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationRecord,
    SyscallErrorCategory,
    operation_outcome_certainty,
)
from perdura.abi.execution.syscall_wait import WAIT_ONLY_SYSCALLS
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneVariable,
)
from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    MessageMeta,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.observability import InterruptedCallReason
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.events import SubscriptionHoldReason
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ProviderAttempt,
    ProviderErrorCode,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.object_reference import OBJECT_GET
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.kernel.communication.models import (
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_state import (
    CODE_RUN_GOAL_CHANGED,
    CODE_RUN_SETTLED,
    FAILED_REQUEST_FINISH_REASON,
    INFERENCE_CONTEXT_FULL,
    INFERENCE_NOTE_CHARS,
    INFERENCE_NOTE_LIMIT,
    CodeRunClaim,
    CodeRunId,
    CodeRunNameCollision,
    CodeRunOperationSummary,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettlement,
    CodeRunState,
    CodeRunStillRunning,
    CodeRunSubmission,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceContextFull,
    InferenceLifecycle,
    InferenceNote,
    InferencePhase,
    InferenceTurnRecord,
    NamespaceView,
    NamespaceWriter,
    RequestFinish,
)
from perdura.kernel.context.code_run_state import (
    SUBMIT_CODE_RUN as SUBMIT_CODE_RUN,
)
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.context_editing import (
    CONTEXT_EDITED,
    ContextEdited,
    apply_context_edit,
    context_edited_message,
)
from perdura.kernel.context.context_sections import (
    CitedReads,
    ContextEdit,
    EditSources,
)
from perdura.kernel.context.events.pending_firings import require_pending_firing
from perdura.kernel.context.maintenance_effect import (
    MaintenanceEffect,
    measure_maintenance,
)
from perdura.kernel.context.operation_state import settle_captured_files
from perdura.kernel.context.scheduling.models import (
    EventTimerTarget,
    ScheduleCancelled,
    ScheduleCancelReason,
    SchedulePhase,
)
from perdura.kernel.context.scheduling.reducer import reduce_schedule_cancelled
from perdura.kernel.context.source_basis import (
    cited_reads,
    code_run_reads,
    inference_claims,
    instructions_read,
    maintained_entries,
)
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.context.work.operations import operation_work_item_id
from perdura.kernel.execution.captured_file_operations import with_source_reads
from perdura.kernel.execution.models import StepProgress, text_sha256
from perdura.kernel.execution.namespace_generation import NamespaceLineageEntry
from perdura.kernel.execution.observation_deltas import variable_deltas_between
from perdura.kernel.execution.progress import (
    code_run_observation_digest,
    code_run_state_changed,
    execution_progress,
)
from perdura.kernel.execution.provider_calls import InterruptedCall
from perdura.kernel.inbox.entries import inbox_entry, inbox_entry_named
from perdura.kernel.inbox.inputs import inbox_id, is_opening_input
from perdura.kernel.inbox.wake_table import code_run_settlement_wakes
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import original_invocation, run_by_id, run_position
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    SchemaVersion,
    WorkItemId,
)
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

CLAIM_CODE_RUN = CommandName("code_run.claim")
SETTLE_CODE_RUN = CommandName("code_run.settle")
RELEASE_CODE_RUN = CommandName("code_run.release")
REMIND_CODE_RUN = CommandName("code_run.remind")
CANCEL_CODE_RUN = CommandName("code_run.cancel")
# The wire names predate private model text and stay as the retained log
# records them.
END_INFERENCE = CommandName("inference.record_reply")
RECORD_INFERENCE_REQUEST = CommandName("inference.record_request")
END_FULL_INFERENCE = CommandName("inference.end_full")
CODE_RUN_SUBMITTED = parse_message_name("code_run.submitted")
INFERENCE_ENDED = parse_message_name("inference.reply_recorded")
INFERENCE_REQUEST_RECORDED = parse_message_name("inference.request_recorded")
CODE_RUN_NAMESPACE_OBSERVED = parse_message_name("code_run.namespace_observed")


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
    # When the model call that submitted this code began.
    requested_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class InferenceEnded(BaseModel):
    """An inference whose last turn called no tool, with that turn's text.

    The text is the model's own and is sent to nobody.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_id: OperationId
    goal_revision: int = Field(ge=0)
    inference_origin: ContextInferenceOrigin | None = None
    provider_completion: Annotated[
        JsonValue, ExternalProtocolData(protocol="provider.model-completion")
    ]
    inference_turn: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None
    )
    # When the model call that ended the inference began.
    requested_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # What publishing the Maintenance revision this inference ends changes;
    # absent for every other inference and for earlier settlements.
    maintenance_effect: MaintenanceEffect | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class InferenceRequestRecorded(BaseModel):
    """A model request that neither submitted code nor ended its inference.

    Either the provider answered with something that cannot run, kept with
    what the model is told about it, or the request failed, or something else
    ended it: a cancel, a pause, a Host stop or an error of the runtime.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    inference_origin: ContextInferenceOrigin
    inference_turn: int = Field(ge=0)
    requested_at: OccurredAt
    provider_completion: Annotated[
        JsonValue, ExternalProtocolData(protocol="provider.model-completion")
    ] = None
    problem: str | None = Field(default=None, min_length=1)
    failure: ProviderErrorCode | None = None
    # Every provider call of a failed request, the failing one last.
    calls: tuple[ProviderAttempt, ...] = ()
    # The call after them that had no outcome when the request was ended.
    interrupted: InterruptedCall | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    progress_chain: str | None = None
    progress: StepProgress | None = None
    # The consecutive answers and CodeRuns without progress reached the limit.
    progress_limited: bool = False

    @model_validator(mode="after")
    def _require_one_outcome(self) -> Self:
        answered = self.provider_completion is not None and self.problem is not None
        failed = self.failure is not None and bool(self.calls)
        if [answered, failed, self.interrupted is not None].count(True) != 1:
            raise ValueError(
                "A recorded request was answered with a problem, failed in a call "
                "or was interrupted in one"
            )
        return self

    def finish(self) -> RequestFinish:
        if self.provider_completion is None:
            last = () if self.interrupted is None else (self.interrupted,)
            return RequestFinish(
                FAILED_REQUEST_FINISH_REASON,
                tuple(call.usage for call in (*self.calls, *last)),
                (
                    *(call.code for call in self.calls),
                    *(InterruptedCallReason.INTERRUPTED for _ in last),
                ),
            )
        return RequestFinish.of_completion(
            ModelCompletion.model_validate(self.provider_completion)
        )


class EndInference(RecordCodeRunTransition):
    ended: InferenceEnded


class RecordInferenceRequest(RecordCodeRunTransition):
    request: InferenceRequestRecorded
    # The consecutive no-progress limit a rejected answer is judged against.
    progress_limit: int = Field(default=5, ge=1)


class EndFullInference(RecordCodeRunTransition):
    context_id: ContextId
    inference_origin: ContextInferenceOrigin
    conversation_reply_to: MessageId | None = None
    progress_limited: bool = False
    reason: str = Field(min_length=1)


class SubmitCodeRun(RecordCodeRunTransition):
    submission: CodeRunSubmission
    provider_completion: Annotated[
        JsonValue, ExternalProtocolData(protocol="provider.model-completion")
    ] = None
    requested_at: OccurredAt | None = None


class ClaimCodeRun(RecordCodeRunTransition):
    claim: CodeRunClaim


class CodeRunReleased(BaseModel):
    """Historical: an inference stopped waiting for its CodeRun.

    Earlier logs recorded the end of a code window this way; nothing records
    it now, and replaying one changes nothing.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId
    context_id: ContextId


class CodeRunCancelRequested(BaseModel):
    """Someone asked to stop one CodeRun; the others keep running."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code_run_id: CodeRunId
    context_id: ContextId
    reason: str = Field(min_length=1, max_length=500)


class RemindCodeRun(RecordCodeRunTransition):
    reminder: CodeRunStillRunning


class ReleaseCodeRun(RecordCodeRunTransition):
    release: CodeRunReleased


class CancelCodeRun(RecordCodeRunTransition):
    cancellation: CodeRunCancelRequested


class SettleCodeRun(RecordCodeRunTransition):
    settlement: CodeRunSettlement
    # Whether the submitting inference waited in this code's window when the
    # settlement was decided. The window lives only in the Host that runs the
    # inference, so the settler reads it there and states it here.
    awaited: bool = False
    # The consecutive no-progress limit this settlement is judged against.
    progress_limit: int = Field(default=5, ge=1)
    # The resident namespace observed after this CodeRun published it, as the
    # sandbox reported it.
    namespace: Annotated[
        JsonValue, ExternalProtocolData(protocol="sandbox.namespace-observation")
    ] = None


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


def _replace_submission(
    queue: CodeRunState, submission: CodeRunSubmission
) -> CodeRunState:
    return queue.model_copy(
        update={
            "pending": tuple(
                submission if item.code_run_id == submission.code_run_id else item
                for item in queue.pending
            )
        }
    )


def _transition(state: ContextState, fact: BaseModel) -> CodeRunState:
    queue = state.code_runs
    if isinstance(fact, InferenceEnded):
        if (
            fact.context_id != state.record.context_id
            or state.record.lifecycle is not ContextLifecycle.OPEN
            or fact.goal_revision != queue.goal_revision.value
        ):
            raise ContextCommandRefused(
                "Inference end requires its current open Context and goal"
            )
        return queue
    if isinstance(fact, InferenceContextFull):
        if (
            fact.context_id != state.record.context_id
            or state.record.lifecycle is not ContextLifecycle.OPEN
        ):
            raise ContextCommandRefused("A full inference requires its open Context")
        return queue
    if isinstance(fact, InferenceRequestRecorded):
        # The provider answered whatever became of the execution meanwhile.
        if fact.context_id != state.record.context_id or (
            state.code_runs.inference_admission(fact.inference_origin.operation_id)
            is None
            and (
                fact.inference_origin.run_id is None
                or run_position(state, fact.inference_origin.run_id) is None
            )
        ):
            raise ContextCommandRefused("A model request requires its own execution")
        return queue
    if isinstance(fact, CodeRunSubmitted):
        fact = CodeRunSubmission.model_validate(
            fact.model_dump(exclude={"provider_completion", "requested_at"})
        )
        if fact.context_id != state.record.context_id:
            raise ContextCommandRefused("Code submission belongs to another Context")
        if state.record.lifecycle is not ContextLifecycle.OPEN:
            raise ContextCommandRefused("Context is not open for code submissions")
        if fact.goal_revision != queue.goal_revision.value:
            raise ContextCommandRefused("Code submission belongs to a superseded goal")
        if fact.conversation_reply_to is not None:
            _require_reply_input(state, fact.conversation_reply_to)
        if fact.maintenance:
            origin = fact.inference_origin
            staged = state.context_sections.head.maintenance
            if (
                origin is None
                or not _maintenance_inference(state, origin)
                or staged is None
                or not staged.matches(origin.run_id, inference_id=origin.operation_id)
                or fact.conversation_reply_to is not None
            ):
                raise ContextCommandRefused(
                    "Maintenance code requires its own Maintenance inference"
                )
        if (
            queue.submission(fact.code_run_id) is not None
            or queue.settlement(fact.code_run_id) is not None
        ):
            raise ContextCommandRefused("Code submission identity already exists")
        return queue.model_copy(update={"pending": (*queue.pending, fact)})
    if isinstance(fact, CodeRunClaim):
        submission = queue.submission(fact.code_run_id)
        closing_cancellation = (
            state.record.lifecycle is ContextLifecycle.CLOSING
            and submission is not None
            and submission.cancel_reason is not None
        )
        if (
            (
                state.record.lifecycle is not ContextLifecycle.OPEN
                and not closing_cancellation
            )
            or fact.context_id != state.record.context_id
            or submission is None
            or any(claim.code_run_id == fact.code_run_id for claim in queue.running)
            or submission.goal_revision != fact.goal_revision
        ):
            raise ContextCommandRefused("Code claim requires its unclaimed submission")
        return queue.model_copy(update={"running": (*queue.running, fact)})
    if isinstance(fact, CodeRunReleased):
        if fact.context_id != state.record.context_id:
            raise ContextCommandRefused("A CodeRun release names its own Context")
        return queue
    if isinstance(fact, CodeRunStillRunning):
        submission = queue.running_submission(fact.claim_id)
        if (
            fact.context_id != state.record.context_id
            or submission is None
            or submission.code_run_id != fact.code_run_id
            # A blocked event loop is told whatever the reminder interval.
            or (
                submission.progress_reminder_seconds is None
                and fact.blocked_loop_seconds is None
            )
        ):
            raise ContextCommandRefused(
                "A progress reminder requires its running CodeRun"
            )
        return queue
    if isinstance(fact, CodeRunCancelRequested):
        submission = queue.submission(fact.code_run_id)
        if fact.context_id != state.record.context_id or submission is None:
            raise ContextCommandRefused("Only an unsettled CodeRun can be cancelled")
        if submission.cancel_reason is not None:
            return queue
        return _replace_submission(
            queue, submission.model_copy(update={"cancel_reason": fact.reason})
        )
    if isinstance(fact, CodeRunSettlement):
        if fact.claim not in queue.running:
            raise ContextCommandRefused(
                "Code settlement does not match a running claim"
            )
        return queue.model_copy(
            update={
                "pending": tuple(
                    item
                    for item in queue.pending
                    if item.code_run_id != fact.claim.code_run_id
                ),
                "running": tuple(
                    claim for claim in queue.running if claim != fact.claim
                ),
                "settled": (
                    *queue.settled,
                    fact.current_projection(),
                ),
            }
        )
    raise ValueError("Unknown code run fact")


def _with_file_reads(
    state: ContextState, settlement: CodeRunSettlement, anchor: MessageMeta
) -> ContextState:
    """The Context with the reads a settlement carries in its ledger."""

    origin = CodeRunOperationOrigin(claim_message_id=settlement.claim.claim_id)
    if settlement.captured_files is not None:
        state = settle_captured_files(
            state,
            settlement.captured_files,
            context_id=settlement.claim.context_id,
            run_id=None,
            origin=origin,
            anchor=anchor,
        )
    if settlement.source_reads is None:
        return state
    return state.model_copy(
        update={
            "operations": with_source_reads(
                state.operations,
                settlement.source_reads,
                context_id=settlement.claim.context_id,
                origin=origin,
                anchor=anchor,
            )
        }
    )


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    if not isinstance(state, ContextState):
        raise ValueError("Code run reducer requires Context state")
    data = message.data
    submission = (
        state.code_runs.submission(data.claim.code_run_id)
        if isinstance(data, CodeRunSettlement)
        else None
    )
    queue = _transition(state, data)
    if isinstance(data, CodeRunSubmitted):
        *earlier, submitted = queue.pending
        queue = queue.model_copy(
            update={
                "pending": (
                    *earlier,
                    submitted.model_copy(update={"submitted_at": message.meta.at}),
                )
            }
        )
    queue = _with_records(state, queue, data, message)
    if isinstance(data, CodeRunSettlement):
        state = _hold_failing_subscription(state, submission, data)
        state = _with_file_reads(state, data, message.meta)
    if isinstance(data, CodeRunSettlement) and data.namespace_commit is not None:
        committed = data.namespace_commit
        if (
            committed.generation.step_terminal_message_id != message.meta.id
            or committed.predecessor != state.namespace_head
            or data.claim.goal_revision != state.code_runs.goal_revision.value
            or submission is None
            # Maintenance curates the context; what its code binds is not
            # the Agent's namespace.
            or submission.maintenance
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
    if isinstance(data, InferenceEnded):
        queue = _with_note(queue, data, message)
    state = state.model_copy(update={"code_runs": queue})
    if isinstance(data, CodeRunSubmitted):
        origin = data.inference_origin
        if origin is None:
            return state
        run = _require_open_inference(state, origin)
        if data.inference_turn is not None:
            # A code tool call inside an inference's tool loop: the inference
            # goes on and ends with its reply.
            return state
        # A submission without a turn ended its inference: maintenance, and
        # every submission committed before inferences ran a tool loop.
    elif isinstance(data, InferenceEnded):
        origin = data.inference_origin
        if origin is None:
            return state
        if data.inference_id != origin.operation_id:
            raise ContextCommandRefused(
                "Inference result requires its exact queued execution and input"
            )
        run = _require_open_inference(state, origin)
    elif isinstance(data, InferenceContextFull):
        origin = data.inference_origin
        run = _require_open_inference(state, origin)
        if _maintenance_inference(state, origin):
            raise ContextCommandRefused("Maintenance does not wait for Maintenance")
    else:
        return state
    if isinstance(run, InferenceAdmission):
        state = state.model_copy(
            update={
                "code_runs": state.code_runs.with_inference_lifecycle(
                    run.origin.operation_id,
                    InferenceLifecycle(
                        phase=InferencePhase.SUCCEEDED,
                        terminal_message_id=message.meta.id,
                        settled_at=message.meta.at,
                    ),
                )
            }
        )
        position = (
            None
            if run.origin.run_id is None
            else run_position(state, run.origin.run_id)
        )
        # Only existing historical Run records have a legacy projection to
        # advance. Newly admitted native Inferences never create one.
        historical = None if position is None else legacy_runs.run_at(state, position)
    else:
        historical = run
    if historical is not None:
        settled = historical.model_copy(
            update={
                "phase": RunPhase.SUCCEEDED,
                "transition_message_id": message.meta.id,
                "transitioned_at": message.meta.at,
                "settled_at": message.meta.at,
            }
        )
        state = state.with_execution(settled)
    read = (
        _inputs_read_by_code(state, origin, data.requested_at)
        if isinstance(data, InferenceEnded)
        else ()
    )
    if read:
        claim = InputClaim(
            kind=InputClaimKind.INFERENCE, consumer_id=str(origin.operation_id)
        )
        state = state.model_copy(
            update={
                "inbox": state.inbox.replaced(
                    {
                        item.message_id: item.model_copy(update={"claimed_by": claim})
                        for item in state.inbox.entries
                        if item.message_id in read
                    }
                )
            }
        )
    return state


def _inputs_read_by_code(
    state: ContextState,
    origin: ContextInferenceOrigin,
    last_requested_at: OccurredAt | None,
) -> tuple[MessageId, ...]:
    """The pending messages this inference's code read with `me.get`.

    Only code whose result the inference received inline counts, and only a
    message that arrived before the inference's last model request: that
    request showed the model what the code read, so the message needs no
    inference of its own. A message read by code that ran on in the
    background, or one that arrived after that request, still wakes the next
    inference.
    """

    if last_requested_at is None:
        return ()
    read: set[str] = set()
    for record in state.code_runs.records_for_inference(origin.operation_id):
        settlement = state.code_runs.settlement(record.code_run_id)
        if settlement is None or not settlement.claimed_inline:
            continue
        for summary in settlement.operations:
            if summary.name != OBJECT_GET or summary.outcome is not (
                OperationOutcome.SUCCEEDED
            ):
                continue
            operation = state.operations.get(summary.operation_id)
            if operation is None:
                continue
            arguments = operation.request.arguments
            object_id = (
                arguments.get("object_id") if isinstance(arguments, dict) else None
            )
            if isinstance(object_id, str):
                read.add(object_id)
    # A pending message is unclaimed, and so live.
    return tuple(
        item.message_id
        for item in state.inbox.entries
        if item.unowned
        and item.channel_id is not None
        and (item.source_message_id in read or item.message_id in read)
        and (entry := inbox_entry(state, item.message_id)) is not None
        and entry.at < last_requested_at
    )


def continued_inference(
    state: ContextState, input_message_id: MessageId
) -> InferenceContextFull | None:
    """The full inference whose work an input hands on, when it does."""

    entry = inbox_entry_named(state, input_message_id, INFERENCE_CONTEXT_FULL)
    return None if entry is None else InferenceContextFull.model_validate(entry.body)


def continuation_progress_limited(
    state: ContextState, continued: InferenceContextFull, *, progress_limit: int
) -> bool:
    """Whether a continuing inference begins with its code tool already closed."""

    if continued.progress_limited is not None:
        return continued.progress_limited
    # Earlier full-inference facts kept only the chain. The predecessor's
    # turns retain its last progress verdict, even after the continuation runs.
    for turn in reversed(
        state.code_runs.turns_for_inference(continued.inference_origin.operation_id)
    ):
        if turn.progress is not None:
            return turn.progress.streak >= progress_limit
        if turn.code_run_id is not None:
            settlement = state.code_runs.settlement(turn.code_run_id)
            if settlement is not None:
                return settlement.progress_limited
    return False


def _work_input(state: ContextState, input_message_id: MessageId) -> MessageId:
    """The input an inference's work answers, behind any that ran full."""

    continued = continued_inference(state, input_message_id)
    return input_message_id if continued is None else continued.input_message_id


def settled_answers(
    state: ContextState, input_message_id: MessageId
) -> tuple[MessageId, ...]:
    """The answers a settlement read as input brought for the code that ended."""

    if state.inbox.name_of(input_message_id) != CODE_RUN_SETTLED:
        return ()
    # The CodeRun keeps its settlement after the input that carried it settles.
    record = next(
        (
            record
            for record in reversed(state.code_runs.records)
            if record.settled_message_id == input_message_id
        ),
        None,
    )
    kept = None if record is None else state.code_runs.settlement(record.code_run_id)
    if kept is not None:
        return kept.unread_answers
    entry = inbox_entry_named(state, input_message_id, CODE_RUN_SETTLED)
    return (
        ()
        if entry is None
        else CodeRunSettlement.model_validate(entry.body).unread_answers
    )


def _with_records(
    state: ContextState, queue: CodeRunState, data: BaseModel, message: Message
) -> CodeRunState:
    """Keep what a person finds this CodeRun or Inference turn by."""

    if isinstance(data, CodeRunSubmitted):
        origin = data.inference_origin
        recorded_turn = data.provider_completion is not None and origin is not None
        queue = queue.model_copy(
            update={
                "records": (
                    *queue.records,
                    CodeRunRecord(
                        seq=int(legacy_steps.next_step_seq(state)) + len(queue.records),
                        code_run_id=data.code_run_id,
                        submitted_message_id=message.meta.id,
                        submitted_at=message.meta.at,
                        origin=data.origin,
                        title=data.title,
                        inference_id=origin.operation_id
                        if origin is not None
                        and state.code_runs.inference_admission(origin.operation_id)
                        is not None
                        else None,
                        run_id=None if origin is None else origin.run_id,
                        turn_message_id=message.meta.id if recorded_turn else None,
                        subscription_id=data.subscription_id,
                        work_item_ids=_answered_work(state, origin),
                    ),
                )
            }
        )
        return _with_turn(
            state,
            queue,
            message,
            origin=origin,
            turn=data.inference_turn,
            requested_at=data.requested_at,
            finished=_completion_finish(data.provider_completion),
            code_run_id=data.code_run_id,
        )
    if isinstance(data, InferenceEnded):
        return _with_turn(
            state,
            queue,
            message,
            origin=data.inference_origin,
            turn=data.inference_turn,
            requested_at=data.requested_at,
            finished=_completion_finish(data.provider_completion),
        )
    if isinstance(data, InferenceRequestRecorded):
        return _with_turn(
            state,
            queue,
            message,
            origin=data.inference_origin,
            turn=data.inference_turn,
            requested_at=data.requested_at,
            finished=data.finish(),
            progress_chain=data.progress_chain,
            progress=data.progress,
        )
    if not isinstance(data, (CodeRunClaim, CodeRunSettlement)):
        return queue
    claim = data if isinstance(data, CodeRunClaim) else data.claim
    record = queue.record(claim.code_run_id)
    if record is None:
        # Submitted before CodeRuns kept a record.
        return queue
    if isinstance(data, CodeRunClaim):
        return queue.with_record(
            record.model_copy(
                update={
                    "claim_id": claim.claim_id,
                    "started_at": message.meta.at,
                    "limit": claim.limit,
                }
            )
        )
    return queue.with_record(
        record.model_copy(
            update={
                "settled_message_id": message.meta.id,
                "settled_at": message.meta.at,
                "work_item_ids": tuple(
                    dict.fromkeys(
                        (
                            *record.work_item_ids,
                            *code_run_work_item_ids(state, claim.claim_id),
                        )
                    )
                ),
            }
        )
    )


def _completion_finish(recorded: JsonValue) -> RequestFinish | None:
    if recorded is None:
        return None
    return RequestFinish.of_completion(ModelCompletion.model_validate(recorded))


def _with_turn(
    state: ContextState,
    queue: CodeRunState,
    message: Message,
    *,
    origin: ContextInferenceOrigin | None,
    turn: int | None,
    requested_at: OccurredAt | None,
    finished: RequestFinish | None,
    code_run_id: CodeRunId | None = None,
    progress_chain: str | None = None,
    progress: StepProgress | None = None,
) -> CodeRunState:
    if origin is None or finished is None:
        return queue
    return queue.model_copy(
        update={
            "turns": (
                *queue.turns,
                InferenceTurnRecord(
                    seq=len(queue.turns),
                    message_id=message.meta.id,
                    run_id=origin.run_id,
                    inference_id=origin.operation_id,
                    turn=turn or 0,
                    requested_at=requested_at,
                    completed_at=message.meta.at,
                    model_id=_inference_model(state, origin),
                    finish_reason=finished.reason,
                    usages=finished.usages,
                    failure_codes=finished.failure_codes,
                    code_run_id=code_run_id,
                    work_item_ids=()
                    if code_run_id is not None
                    else _served_work(state, queue, origin),
                    progress_chain=progress_chain,
                    progress=progress,
                ),
            )
        }
    )


def _served_work(
    state: ContextState, queue: CodeRunState, origin: ContextInferenceOrigin
) -> tuple[WorkItemId, ...]:
    """The WorkItems an Inference answered or changed through its CodeRuns."""

    return tuple(
        dict.fromkeys(
            (
                *_answered_work(state, origin),
                *(
                    identity
                    for record in queue.records_for_inference(origin.operation_id)
                    for identity in record.work_item_ids
                ),
            )
        )
    )


def _answered_work(
    state: ContextState, origin: ContextInferenceOrigin | None
) -> tuple[WorkItemId, ...]:
    """The delegated WorkItems whose request this CodeRun's Inference answers."""

    if origin is None:
        return ()
    answered = _work_input(state, origin.input_message_id)
    return tuple(
        item.work_item_id
        for item in state.work.items
        if item.delegation is not None
        and item.delegation.request_message_id == answered
    )


def code_run_work_item_ids(
    state: ContextState, claim_id: MessageId
) -> tuple[WorkItemId, ...]:
    """The WorkItems one CodeRun changed, read from its settled Operations."""

    return tuple(
        dict.fromkeys(
            identity
            for operation in state.operations.of_code_run(claim_id)
            if (identity := operation_work_item_id(operation)) is not None
            and state.work.items_by_id().get(identity) is not None
        )
    )


def served_work_item_ids(
    state: ContextState, record: CodeRunRecord
) -> tuple[WorkItemId, ...]:
    """The WorkItems a CodeRun serves, kept with its current record.

    A full history reader can also see the calls of older, unsettled records
    that were committed before each successful Work call kept its owner here.
    """

    if (
        isinstance(state, CurrentContextState)
        or record.settled_at is not None
        or record.claim_id is None
    ):
        return record.work_item_ids
    return tuple(
        dict.fromkeys(
            (*record.work_item_ids, *code_run_work_item_ids(state, record.claim_id))
        )
    )


def _with_note(
    queue: CodeRunState, ended: InferenceEnded, message: Message
) -> CodeRunState:
    """Keep the inference's own closing text for the prompts after it."""

    text = ModelCompletion.model_validate(ended.provider_completion).content.strip()
    if not text:
        return queue
    note = InferenceNote(
        inference_id=ended.inference_id,
        input_message_id=None
        if ended.inference_origin is None
        else ended.inference_origin.input_message_id,
        text=text[:INFERENCE_NOTE_CHARS],
        at=message.meta.at,
    )
    return queue.model_copy(
        update={"notes": (*queue.notes, note)[-INFERENCE_NOTE_LIMIT:]}
    )


def _reduce_namespace_view(state: BaseModel, message: Message) -> BaseModel:
    if not isinstance(state, ContextState) or not isinstance(
        message.data, NamespaceView
    ):
        raise ValueError("Namespace view reducer requires Context state")
    head = state.namespace_head
    if head is None or head.code_run_claim_id != message.data.claim_id:
        raise ContextCommandRefused(
            "A namespace view must describe the current Context namespace"
        )
    return state.model_copy(
        update={
            "code_runs": state.code_runs.model_copy(
                update={"namespace_view": message.data}
            )
        }
    )


def _namespace_view(
    state: ContextState,
    settlement: CodeRunSettlement,
    observation: AgentDataPlaneNamespaceObservation,
) -> NamespaceView:
    """Name the CodeRun that last changed each observed value."""

    queue = state.code_runs
    previous = queue.namespace_view
    if previous is not None:
        earlier = previous.observed()
        unchanged_writers = {
            variable.public_path: variable.last_changed_step_id
            for variable in earlier.variables
        }
        for delta in variable_deltas_between(observation, earlier):
            unchanged_writers.pop(delta.public_path, None)
        # The sandbox stamps assignments and mutable accesses. An unchanged
        # value retains its actual writer in the native namespace view.
        variables: list[AgentDataPlaneVariable] = []
        for variable in observation.variables:
            writer = unchanged_writers.get(
                variable.public_path, variable.last_changed_step_id
            )
            if writer != variable.last_changed_step_id:
                variable = variable.model_copy(update={"last_changed_step_id": writer})
            variables.append(variable)
        observation = observation.model_copy(update={"variables": tuple(variables)})
    claims = {
        str(claim)
        for claim in (
            *(variable.last_changed_step_id for variable in observation.variables),
            *(function.last_modified_step_id for function in observation.functions),
        )
        if claim is not None
    }
    writers: list[NamespaceWriter] = []
    for claim_id in sorted(claims):
        if claim_id == settlement.claim.claim_id:
            claim = settlement.claim
        else:
            claim = queue.running_claim(MessageId(claim_id))
        if claim is not None:
            submission = queue.submission(claim.code_run_id)
            writers.append(
                NamespaceWriter(
                    claim_id=claim.claim_id,
                    code_run_id=claim.code_run_id,
                    title=None if submission is None else submission.title,
                )
            )
            continue
        known = None if previous is None else previous.writer(claim_id)
        if known is None:
            known = next(
                (
                    NamespaceWriter(
                        claim_id=item.claim.claim_id,
                        code_run_id=item.claim.code_run_id,
                    )
                    for item in queue.settled
                    if item.claim.claim_id == claim_id
                ),
                None,
            )
        if known is not None:
            writers.append(known)
    return NamespaceView(
        claim_id=settlement.claim.claim_id,
        observation=observation.model_dump(mode="json"),
        writers=tuple(writers),
    )


def _inference_model(state: ContextState, origin: ContextInferenceOrigin) -> str | None:
    admission = state.code_runs.inference_admission(origin.operation_id)
    if admission is not None:
        return admission.model_id
    if origin.run_id is None:
        raise ContextCommandRefused("Model request requires its admitted Inference")
    return run_by_id(state, origin.run_id).effective_model_id


def _maintenance_inference(state: ContextState, origin: ContextInferenceOrigin) -> bool:
    admission = state.code_runs.inference_admission(origin.operation_id)
    if admission is not None:
        return admission.maintenance
    if origin.run_id is None:
        raise ContextCommandRefused("Maintenance requires its admitted Inference")
    return is_idle_maintenance(run_by_id(state, origin.run_id).invocation)


def _inference_still_awaits(
    state: ContextState, submission: CodeRunSubmission | None, *, awaited: bool
) -> bool:
    """Whether the inference that waits for this CodeRun inline is still open."""
    if submission is None or not awaited:
        return False
    origin = submission.inference_origin
    if origin is None:
        return False
    admission = state.code_runs.inference_admission(origin.operation_id)
    if admission is not None and admission.lifecycle is not None:
        return (
            admission.origin == origin
            and admission.lifecycle.phase is InferencePhase.QUEUED
            and admission.goal_revision == state.code_runs.goal_revision.value
            and state.record.lifecycle is ContextLifecycle.OPEN
            and not state.record.paused
        )
    if origin.run_id is None or run_position(state, origin.run_id) is None:
        return False
    run = run_by_id(state, origin.run_id)
    return (
        run.phase is RunPhase.QUEUED
        and run.invocation.operation_id == origin.operation_id
        and run.cancellation_mode is None
        and run.cancellation_reason is None
        and not run.pause_requested
    )


def _require_open_inference(
    state: ContextState, origin: ContextInferenceOrigin
) -> InferenceAdmission | RunRecord:
    """Resolve the exact open Inference; retained native history can name its old Run."""
    admission = state.code_runs.inference_admission(origin.operation_id)
    if admission is not None and admission.lifecycle is not None:
        if (
            admission.lifecycle.phase is not InferencePhase.QUEUED
            or admission.origin != origin
            or admission.goal_revision != state.code_runs.goal_revision.value
        ):
            raise ContextCommandRefused(
                "Inference result requires its exact queued admission and input"
            )
        return admission
    if origin.run_id is None:
        raise ContextCommandRefused(
            "Inference result requires its exact admitted identity"
        )
    run = run_by_id(state, origin.run_id)
    invocation = run.invocation
    expected_input = original_invocation(state, run).input_message_id
    if (
        run.phase is not RunPhase.QUEUED
        or run.step_ids
        or invocation.operation_id != origin.operation_id
        or expected_input != origin.input_message_id
        or (
            not is_idle_maintenance(invocation)
            and inbox_entry(state, inbox_id(state, origin.input_message_id)) is None
            and not is_opening_input(state, origin.input_message_id)
        )
    ):
        raise ContextCommandRefused(
            "Inference result requires its exact queued execution and input"
        )
    return run


def _hold_failing_subscription(
    state: ContextState,
    submission: CodeRunSubmission | None,
    settlement: CodeRunSettlement,
) -> ContextState:
    """Pause a subscription that failed too often in a row or ended unknown.

    A held timer keeps no pending schedule: resuming it arms the next one.
    """

    if (
        submission is None
        or submission.subscription_id is None
        or not settlement.progress_limited
    ):
        return state
    record = state.events.get(submission.subscription_id)
    if record is None or record.cancelled or record.hold is not None:
        return state
    schedules = state.schedules
    for schedule in schedules.schedules:
        if (
            schedule.phase is SchedulePhase.PENDING
            and isinstance(schedule.target, EventTimerTarget)
            and schedule.target.subscription_id == submission.subscription_id
        ):
            schedules = reduce_schedule_cancelled(
                schedules,
                ScheduleCancelled(
                    schedule_id=schedule.schedule_id,
                    reason=ScheduleCancelReason.OWNER_CANCELLED,
                ),
            )
    return state.model_copy(
        update={
            "events": state.events.replace(
                record.model_copy(
                    update={
                        "hold": SubscriptionHoldReason.OUTCOME_UNKNOWN
                        if settlement.progress is None
                        else SubscriptionHoldReason.CONSECUTIVE_FAILURES
                    }
                )
            ),
            "schedules": schedules,
        }
    )


_SPECS = (
    (SUBMIT_CODE_RUN, SubmitCodeRun, CODE_RUN_SUBMITTED, CodeRunSubmitted),
    (END_INFERENCE, EndInference, INFERENCE_ENDED, InferenceEnded),
    (
        RECORD_INFERENCE_REQUEST,
        RecordInferenceRequest,
        INFERENCE_REQUEST_RECORDED,
        InferenceRequestRecorded,
    ),
    (
        END_FULL_INFERENCE,
        EndFullInference,
        INFERENCE_CONTEXT_FULL,
        InferenceContextFull,
    ),
    (CLAIM_CODE_RUN, ClaimCodeRun, "code_run.claimed", CodeRunClaim),
    (RELEASE_CODE_RUN, ReleaseCodeRun, "code_run.released", CodeRunReleased),
    (
        REMIND_CODE_RUN,
        RemindCodeRun,
        "code_run.still_running",
        CodeRunStillRunning,
    ),
    (
        CANCEL_CODE_RUN,
        CancelCodeRun,
        "code_run.cancel_requested",
        CodeRunCancelRequested,
    ),
    (SETTLE_CODE_RUN, SettleCodeRun, "code_run.settled", CodeRunSettlement),
)


def code_run_message_definitions() -> tuple[MessageDefinition, ...]:
    return (
        *(
            MessageDefinition(
                name=parse_message_name(name),
                scope=MessageScope.CONTEXT,
                payload=payload,
                schema_version=SchemaVersion(1),
                reducer=_reduce,
            )
            for _, _, name, payload in _SPECS
        ),
        MessageDefinition(
            name=CODE_RUN_NAMESPACE_OBSERVED,
            scope=MessageScope.CONTEXT,
            payload=NamespaceView,
            schema_version=SchemaVersion(1),
            reducer=_reduce_namespace_view,
        ),
    )


def _authorize(data: BaseModel, state: BaseModel) -> bool:
    return isinstance(data, RecordCodeRunTransition) and isinstance(state, ContextState)


def _name_collisions(
    queue: CodeRunState, submission: CodeRunSubmission
) -> tuple[CodeRunNameCollision, ...]:
    written = frozenset(submission.write_names)
    return tuple(
        CodeRunNameCollision(name=name, code_run_id=other.code_run_id)
        for other in queue.pending
        for name in sorted(written.intersection(other.write_names))
    )


def _inference_chain(state: ContextState, origin: ContextInferenceOrigin) -> str:
    """What an inference counts progress on: its own chain, or its predecessor's."""

    continued = continued_inference(state, origin.input_message_id)
    return (
        f"inference:{origin.operation_id}"
        if continued is None
        else continued.progress_chain
    )


def _progress_chain(
    state: ContextState, submission: CodeRunSubmission | None
) -> str | None:
    if submission is None:
        return None
    if submission.subscription_id is not None:
        return f"subscription:{submission.subscription_id}"
    if submission.inference_origin is not None:
        return _inference_chain(state, submission.inference_origin)
    return None


def _chain_progress(state: ContextState, chain: str) -> tuple[StepProgress | None, ...]:
    """The verdicts of one chain's CodeRuns and rejected answers, newest first."""

    queue = state.code_runs
    settled = tuple(
        item for item in reversed(queue.settled) if item.progress_chain == chain
    )
    rejected = tuple(
        turn for turn in reversed(queue.turns) if turn.progress_chain == chain
    )
    if not rejected:
        return tuple(item.progress for item in settled)
    verdicts = [
        (record.settled_at or 0.0, item.progress)
        for item in settled
        if (record := queue.record(item.claim.code_run_id)) is not None
    ]
    verdicts.extend((turn.completed_at, turn.progress) for turn in rejected)
    return tuple(
        progress
        for _, progress in sorted(verdicts, key=lambda entry: entry[0], reverse=True)
    )


def _judged_request(
    state: ContextState, data: RecordInferenceRequest
) -> InferenceRequestRecorded:
    """A recorded request with its no-progress verdict.

    An answer that cannot run did nothing, however it differs from the one
    before, so each one adds to the streak. A failed request says nothing
    about the model's progress.
    """

    request = data.request
    if any(
        turn.turn == request.inference_turn
        for turn in state.code_runs.turns_for_inference(
            request.inference_origin.operation_id
        )
    ):
        raise ContextCommandRefused(
            "The command that ended the inference recorded this request"
        )
    if request.problem is None:
        return request
    chain = _inference_chain(state, request.inference_origin)
    earlier = _chain_progress(state, chain)
    previous = earlier[0] if earlier else None
    streak = 1 if previous is None else previous.streak + 1
    return request.model_copy(
        update={
            "progress_chain": chain,
            "progress": StepProgress(
                observation_digest=text_sha256(request.problem),
                new_input=False,
                state_changed=False,
                streak=streak,
            ),
            "progress_limited": streak >= data.progress_limit,
        }
    )


def _effect_unknown(
    settlement: CodeRunSettlement, operations: tuple[OperationRecord, ...]
) -> bool:
    """Whether lost code left a call that may have changed something.

    An orderly stop of the Host ended the code and its calls itself. A call that
    only observes or waits can run again without harm, and one with a recorded
    end is known.
    """

    return (
        settlement.outcome is CodeRunOutcome.INTERRUPTED
        and not settlement.stopped_by_host
        and any(
            operation_outcome_certainty(operation.phase, operation.outcome)
            is OperationOutcomeCertainty.MAY_HAVE_RUN
            and operation.request.tool_effect is not ToolEffect.OBSERVE
            and operation.request.name not in WAIT_ONLY_SYSCALLS
            for operation in operations
        )
    )


def _firing_progress(
    state: ContextState, chain: str, settlement: CodeRunSettlement, *, succeeded: bool
) -> StepProgress:
    """A firing's verdict: only failures in a row since the last pause add up.

    A firing with an unknown effect has none, and pauses by itself.
    """

    last = next(
        (
            item
            for item in reversed(state.code_runs.settled)
            if item.progress_chain == chain
            and (item.progress is not None or item.progress_limited)
        ),
        None,
    )
    failures = (
        0
        if last is None or last.progress is None or last.progress_limited
        else last.progress.streak
    )
    return StepProgress(
        observation_digest=text_sha256(settlement.outcome.value),
        new_input=False,
        state_changed=False,
        streak=0 if succeeded else failures + 1,
    )


def _settled_progress(
    state: ContextState,
    submission: CodeRunSubmission | None,
    settlement: CodeRunSettlement,
    operations: tuple[OperationRecord, ...],
) -> tuple[str | None, StepProgress | None]:
    chain = _progress_chain(state, submission)
    if (
        submission is None
        or chain is None
        or settlement.outcome is CodeRunOutcome.CANCELLED
        or (submission.subscription_id is not None and settlement.stopped_by_host)
    ):
        return chain, None
    succeeded = settlement.outcome in {
        CodeRunOutcome.SUCCEEDED,
        CodeRunOutcome.NEEDS_DECISION,
    }
    if submission.subscription_id is not None:
        if _effect_unknown(settlement, operations):
            return chain, None
        return chain, _firing_progress(state, chain, settlement, succeeded=succeeded)
    digest = code_run_observation_digest(
        code=submission.canonical_code,
        outcome=settlement.outcome.value,
        failed=not succeeded,
        exception_type=settlement.exception_type,
        failed_line=None
        if settlement.stopped_at is None
        else settlement.stopped_at.line,
        printed=settlement.stdout_tail + settlement.stderr_tail,
        value_excerpt=settlement.value_excerpt,
        inputs_digest=text_sha256(submission.inputs.model_dump_json()),
        operations=operations,
    )
    return chain, execution_progress(
        new_input=False,
        state_changed=code_run_state_changed(
            succeeded=succeeded,
            namespace_written=settlement.namespace_commit is not None
            and bool(submission.write_names),
            operations=operations,
        ),
        observation_digest=digest,
        earlier=_chain_progress(state, chain),
    )


# The refusals the end of cancelled code tells, the latest ones.
_REFUSALS_TOLD = 3


def _with_refusals(
    fact: CodeRunSettlement, operations: tuple[OperationRecord, ...]
) -> CodeRunSettlement:
    """Cancelled code with why its last calls were refused.

    It may have ended before it read a refusal, and it leaves no traceback.
    """

    if fact.outcome is not CodeRunOutcome.CANCELLED or fact.traceback:
        return fact
    refused = dict.fromkeys(
        operation.error.agent_sentence
        for operation in operations
        if operation.error is not None
        and operation.error.category is SyscallErrorCategory.POLICY
    )
    if not refused:
        return fact
    reasons = " ".join(list(refused)[-_REFUSALS_TOLD:])
    return fact.model_copy(
        update={"detail": f"{fact.detail}. {reasons}" if fact.detail else reasons}
    )


def _settlement_fact(
    state: ContextState, data: SettleCodeRun
) -> tuple[CodeRunSettlement, CodeRunSubmission | None]:
    claim = data.settlement.claim
    submission = state.code_runs.submission(claim.code_run_id)
    anchor = (
        submission.conversation_reply_to
        if submission is not None and submission.inference_origin is not None
        else None
    )
    operations = tuple(
        operation
        for operation in state.operations.of_code_run(claim.claim_id)
        # Reading a file is not something the code did to anything, so it
        # neither shows in the settlement nor counts as progress.
        if operation.request.name not in {TOOL_OUTCOME_SYSCALL, FILE_READ_OPERATION}
    )
    lost_waits = {
        str(operation.operation_id)
        for operation in operations
        if operation.outcome is not OperationOutcome.SUCCEEDED
        # An answer to a call's approval was for that call alone.
        and operation.authorization is None
    }
    admission = (
        state.code_runs.inference_admission(submission.inference_origin.operation_id)
        if submission is not None and submission.inference_origin is not None
        else None
    )
    fact = data.settlement.model_copy(
        update={
            "inference_skill_pins": None
            if admission is None
            else admission.current_execution_skills,
            "conversation_reply_to": anchor,
            "claimed_message_id": None
            if submission is None
            else submission.claimed_message_id,
            "operations": tuple(
                CodeRunOperationSummary(
                    operation_id=operation.operation_id,
                    name=operation.request.name,
                    outcome=operation.outcome,
                    certainty=operation_outcome_certainty(
                        operation.phase, operation.outcome
                    ),
                )
                for operation in operations
            ),
            # Code that has not ended holds what it claimed live.
            "unread_answers": tuple(
                item.message_id
                for item in state.inbox.entries
                if item.claimed_by is not None
                and item.claimed_by.kind is InputClaimKind.CODE
                and item.claimed_by.consumer_id in lost_waits
            ),
        }
    )
    committed = fact.namespace_commit
    unexplained = fact.outcome not in {
        CodeRunOutcome.CANCELLED,
        CodeRunOutcome.INTERRUPTED,
    } or (fact.outcome is CodeRunOutcome.CANCELLED and not fact.detail)
    if committed is not None and (
        committed.predecessor != state.namespace_head
        or claim.goal_revision != state.code_runs.goal_revision.value
        or state.record.lifecycle is not ContextLifecycle.OPEN
    ):
        fact = fact.model_copy(
            update={
                "outcome": CodeRunOutcome.CANCELLED,
                "namespace_commit": None,
                "decision": None,
                # Code already cancelled keeps the reason it was cancelled for.
                "detail": fact.detail
                if fact.outcome is CodeRunOutcome.CANCELLED
                else "The Context changed before its CodeRun namespace could commit",
            }
        )
    if unexplained and claim.goal_revision != state.code_runs.goal_revision.value:
        # The refusal of its next call can end this code before the Host
        # cancels it. Either way it ended because its instructions changed.
        fact = fact.model_copy(
            update={
                "outcome": CodeRunOutcome.CANCELLED,
                "decision": None,
                "detail": CODE_RUN_GOAL_CHANGED,
            }
        )
    fact = _with_refusals(fact, operations)
    chain, progress = _settled_progress(state, submission, fact, operations)
    limited = (
        submission is not None
        and submission.subscription_id is not None
        and _effect_unknown(fact, operations)
        if progress is None
        else progress.streak >= data.progress_limit
    )
    # A window that closed, or an inference that ended (a Host stop, a
    # Context cancel), leaves the result to wake the Agent as background code.
    inline = _inference_still_awaits(state, submission, awaited=data.awaited)
    fact = fact.model_copy(
        update={
            "progress_chain": chain,
            "progress": progress,
            "progress_limited": limited,
            "claimed_inline": inline,
        }
    )
    return (
        fact.model_copy(
            update={
                "wakes": fact.claim.goal_revision == state.code_runs.goal_revision.value
                and code_run_settlement_wakes(
                    submission,
                    claimed_inline=inline,
                    outcome=fact.outcome,
                    operations=fact.operations,
                    progress_limited=limited,
                )
            }
        ),
        submission,
    )


def _edit_sources(
    state: ContextState, edit: ContextEdit, claim: CodeRunClaim
) -> EditSources:
    """What the entries this edit writes rest on, from the recorded reads."""

    changed = [
        item
        for part in (edit.standing, edit.history, edit.tail)
        if part is not None
        for item in part.entries
        if item.text is not None or item.sources is not None
    ]
    references = dict.fromkeys(
        reference for item in changed for reference in item.sources or ()
    )
    edited = {item.id for item in changed if item.id is not None}
    held = {
        read.source
        for entry in maintained_entries(state.context_sections)
        if entry.id in edited
        for read in entry.reads
    }
    return EditSources(
        cited=tuple(
            CitedReads(reference=reference, reads=reads)
            for reference in references
            if (reads := cited_reads(state, reference, claim))
        ),
        renewed=tuple(
            read
            for read in (
                *code_run_reads(state, inference_claims(state, claim.claim_id)),
                instructions_read(state, claim.goal_revision),
            )
            if read.source in held
        )
        if held
        else (),
    )


def _context_edit(
    state: ContextState,
    data: SettleCodeRun,
    fact: CodeRunSettlement,
    submission: CodeRunSubmission | None,
) -> tuple[CodeRunSettlement, tuple[Message, ...]]:
    """Apply the context edit this CodeRun's code left, and say what held.

    The edit is applied by its own fact, committed just before the
    settlement against the state the code read; the settlement keeps only
    what the Agent is told about it.
    """

    edit = fact.context_edit
    if edit is None:
        return fact, ()
    fact = fact.model_copy(update={"context_edit": None})
    if fact.outcome not in {CodeRunOutcome.SUCCEEDED, CodeRunOutcome.NEEDS_DECISION}:
        return (
            fact.model_copy(
                update={
                    "context_notes": (
                        "The CodeRun did not finish, so its me.context edits "
                        "did not apply.",
                    )
                }
            ),
            (),
        )
    origin = None if submission is None else submission.inference_origin
    maintenance_run = None
    maintenance_inference = None
    if submission is not None and submission.maintenance and origin is not None:
        staged = state.context_sections.head.maintenance
        if staged is not None and staged.matches(
            origin.run_id, inference_id=origin.operation_id
        ):
            maintenance_run = staged.run_id
            maintenance_inference = staged.inference_id
    sources = _edit_sources(state, edit, fact.claim)
    _, notes = apply_context_edit(
        state,
        edit,
        author=str(fact.claim.claim_id),
        maintenance_run=maintenance_run,
        maintenance_inference=maintenance_inference,
        now=data.occurred_at,
        links=sources,
    )
    return (
        fact.model_copy(update={"context_notes": notes}),
        (
            context_edited_message(
                ContextEdited(
                    claim_id=fact.claim.claim_id,
                    maintenance_run=maintenance_run,
                    maintenance_inference=maintenance_inference,
                    edit=edit,
                    sources=sources,
                ),
                message_id=derive_message_id(CommandId(str(data.message_id)), 1),
                at=data.occurred_at,
                source=data.source,
            ),
        ),
    )


def _with_maintenance_effect(
    state: ContextState, ended: InferenceEnded
) -> InferenceEnded:
    """Record what the Maintenance revision this inference publishes changes."""

    sections = state.context_sections
    staged = sections.head.maintenance
    origin = ended.inference_origin
    if staged is None or not staged.matches(
        None if origin is None else origin.run_id, inference_id=ended.inference_id
    ):
        return ended
    return ended.model_copy(
        update={"maintenance_effect": measure_maintenance(sections)}
    )


def _decide(data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
    if not isinstance(state, ContextState):
        raise ValueError("Code run command requires Context state")
    edits: tuple[Message, ...] = ()
    # The context edit is applied against what the code read, before the
    # settlement moves the namespace and appends its own tail entry.
    edited: tuple[Message, ...] = ()
    if isinstance(data, SubmitCodeRun):
        require_pending_firing(state, data.submission)
        name = CODE_RUN_SUBMITTED
        submission = data.submission.model_copy(
            update={
                "name_collisions": _name_collisions(state.code_runs, data.submission)
            }
        )
        fact = CodeRunSubmitted(
            **submission.model_dump(),
            provider_completion=data.provider_completion,
            requested_at=data.requested_at,
        )
    elif isinstance(data, EndInference):
        name = INFERENCE_ENDED
        fact = _with_maintenance_effect(state, data.ended)
    elif isinstance(data, RecordInferenceRequest):
        name = INFERENCE_REQUEST_RECORDED
        fact = _judged_request(state, data)
    elif isinstance(data, EndFullInference):
        name = INFERENCE_CONTEXT_FULL
        turns = state.code_runs.turns_for_inference(data.inference_origin.operation_id)
        if not turns:
            raise ContextCommandRefused("A full inference has made a model request")
        fact = InferenceContextFull(
            context_id=data.context_id,
            inference_origin=data.inference_origin,
            input_message_id=_work_input(state, data.inference_origin.input_message_id),
            conversation_reply_to=data.conversation_reply_to,
            progress_chain=_inference_chain(state, data.inference_origin),
            progress_limited=data.progress_limited,
            maintenance_request_id=turns[-1].message_id,
            reason=data.reason,
        )
    elif isinstance(data, ClaimCodeRun):
        name = "code_run.claimed"
        fact = data.claim
        if fact.claim_id != data.message_id:
            raise ContextCommandRefused(
                "Claim identity must match its committed message"
            )
    elif isinstance(data, ReleaseCodeRun):
        name = "code_run.released"
        fact = data.release
    elif isinstance(data, RemindCodeRun):
        name = "code_run.still_running"
        fact = data.reminder
    elif isinstance(data, CancelCodeRun):
        name = "code_run.cancel_requested"
        fact = data.cancellation
    elif isinstance(data, SettleCodeRun):
        name = "code_run.settled"
        fact, head = _settlement_fact(state, data)
        settling = MessageMeta(
            id=data.message_id,
            name=parse_message_name(name),
            at=data.occurred_at,
            source=data.source,
        )
        fact, edited = _context_edit(
            _with_file_reads(state, fact, settling), data, fact, head
        )
        if data.namespace is not None and fact.namespace_commit is not None:
            edits = (
                *edits,
                Message(
                    meta=MessageMeta(
                        id=derive_message_id(CommandId(str(data.message_id)), 2),
                        name=CODE_RUN_NAMESPACE_OBSERVED,
                        at=data.occurred_at,
                        source=data.source,
                        caused_by=data.message_id,
                    ),
                    data=_namespace_view(
                        state,
                        fact,
                        AgentDataPlaneNamespaceObservation.model_validate(
                            data.namespace
                        ),
                    ),
                ),
            )
    else:
        raise ValueError("Unknown code run command")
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
    return (*edited, message, *edits)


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
                (
                    CONTEXT_EDITED,
                    parse_message_name(name),
                    CODE_RUN_NAMESPACE_OBSERVED,
                )
                if command == SETTLE_CODE_RUN
                else (parse_message_name(name),)
            ),
        )
        for command, model, name, _ in _SPECS
    )
