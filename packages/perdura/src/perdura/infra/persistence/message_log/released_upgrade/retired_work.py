"""Turn the Runs and Steps a released build recorded into native records.

A released build ran an Agent's work as Runs of Steps. This transform reads
those records with small frozen decoders of its own and states the same work
in the native shape:

- each Run becomes the Inference admission it was, with its lifecycle;
- each Step becomes a CodeRun record numbered as the Step was, and its
  Agent-level content (code, output, calls, how it ended) becomes an archived
  CodeRun, without the system prompt or the fixed prompt front it was shown;
- each model call a Step made becomes a turn of that Inference, with the
  usage of every provider call it made and the reason each failed call ended;
- the Step's other Operations name the CodeRun instead of the Step.

A Run that waited for input had ended its Inference with the Step exit that
left it waiting; that Message states the end and nothing is appended for it.
What a stopped Host left open is settled here, by the rules the Host applied
when it opened such a store: an operator's pause or cancel ends its Run
paused or cancelled; a pausing Run ends paused and a cancelling one cancelled;
a Run with a restart left stays an open Inference, as one a native Host stop
leaves open, and goes on after the start: its open Step is interrupted by the
upgrade, which its next model turn reads; a Run with no restart left fails as
stopped before it finished, as the released build failed it at its restart,
with its input left for the Context to answer; an Operation that had not
started is cancelled, and one that had started ends with its outcome unknown,
but for a call that opened a workspace or Agent, which ends with the Step that
recorded it or, where a kill cut that Step off, with the call's own result. The log keeps its rows; the settlement time is the latest time the store
records.
"""

from __future__ import annotations

import json
import sqlite3
from bisect import bisect_left
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_inbox_delivery import InputClaimKind
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, SandboxMode
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallResult,
)
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.execution.web_transfer_admission import WebTransferAdmission
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.provider import ProviderErrorCode, UsageMetrics
from perdura.kernel.context.archived_code_run import (
    ArchivedCodeRun,
    ArchivedCodeRunError,
    ArchivedCodeRunStatus,
    ArchivedContextBudget,
    ArchivedToolCall,
    ArchivedTurn,
)
from perdura.kernel.context.code_run_primitives import OUTPUT_TAIL_CHARS
from perdura.kernel.context.code_run_state import (
    CODE_RUN_TITLE_CHARS,
    FAILED_REQUEST_FINISH_REASON,
    CodeRunClaim,
    CodeRunOrigin,
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettlement,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
    InferenceTurnRecord,
    ReleasedRunState,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.entry_text import read_whole
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.inference_admission import (
    INFERENCE_TERMINATED,
    TERMINATE_INFERENCE,
    InferenceTerminated,
    TerminateInference,
)
from perdura.kernel.context.message_migrations import context_message_version
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.execution.namespace_generation import (
    NamespaceGenerationCommit,
    NamespaceLineageEntry,
)
from perdura.kernel.messaging.command import Command, default_fingerprint_projector
from perdura.kernel.messaging.command_registry import hash_command_fingerprint
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_intent_digest,
    derive_message_id,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.syscall.commands import (
    RecordOperation,
)
from perdura.kernel.syscall.interrupted_operation_recovery import (
    settle_interrupted_operation,
)
from perdura.kernel.syscall.messages import CALL_END_MESSAGE_NAMES
from perdura.kernel.syscall.stages import operation_stages
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)
from perdura.primitive.json import JsonObject, JsonValue
from perdura.primitive.text import Keep, fold_text, omission_line
from pydantic import BaseModel, ConfigDict

from ..codec import encode_message_payload
from ..payload_bytes import decode_payload_bytes, encode_payload_bytes
from ..record_payload import pack_record_payload, unpack_record_payload
from ..retired_partitions import RetiredPartition
from .inbox import ReleasedInput
from .namespace_owner import give_generation_to_code_run, store_directory
from .open_requests import give_open_requests_to_context, waiting_on_none
from .retired import captured_payload, decode_retired, drop_retired, write_retired

_LEGACY = "context.legacy_execution"
_RUN_CONFIGURATION = "context.run_configuration"
# The flags work goes on under when its Run's configuration is lost: never
# more than its request had.
_NARROWEST_FLAGS: JsonObject = {
    "sandbox": SandboxMode.READ_ONLY.value,
    "approval": ApprovalPolicy.NEVER.value,
}
_CONFIGURATION_PART = "context.run_configuration_part"
# Where a released build kept Operations: the current ones, and every one.
_CURRENT_OPERATIONS = RetiredPartition.CURRENT_OPERATION
_OPERATION_PARTITIONS = (_CURRENT_OPERATIONS, RetiredPartition.OPERATION)
_MODEL_INFER = "model.infer"
_ADMISSIONS = "context.inference_admission"
_PROVIDER_CODES = frozenset(code.value for code in ProviderErrorCode)
_STOPPED = "Execution stopped before it finished"
# Ends a Step of an open Run in the words a native restart uses.
_HOST_STOPPED = "The Host stopped while this CodeRun ran"
_NOTHING_RAN = "None of its code ran"
_PARTLY_RAN = (
    "It stopped while its code ran: whether the rest ran or took effect is unknown"
)
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context-execution"),
)


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class _Origin(_Frozen):
    message_id: str


class _Driver(_Frozen):
    model_id: str | None = None


class _Invocation(_Frozen):
    run_id: str
    operation_id: str
    context_id: str
    communication_origin: JsonObject | None = None
    wake_message_id: str | None = None
    recovery_of: str | None = None

    @property
    def input_message_id(self) -> str | None:
        origin = self.communication_origin
        if origin is None:
            return self.wake_message_id
        return _Origin.model_validate(origin).message_id


class _Run(_Frozen):
    invocation: _Invocation
    phase: str
    admitted_at: float | None = None
    admitted_message_id: str | None = None
    started_at: float | None = None
    settled_at: float | None = None
    transition_message_id: str | None = None
    transitioned_at: float | None = None
    configuration_ref: JsonObject
    error: JsonObject | None = None
    pause_requested: bool = False
    system_recovery_ceiling: int = 0
    system_recovery_restarts: int = 0
    cancellation_reason: str | None = None
    permission_goal_epoch: int = 0
    responsible_endpoint_id: str
    execution_skills: tuple[JsonObject, ...] = ()
    driver: _Driver = _Driver()


class _Developer(_Frozen):
    summary: str | None = None


class _StepError(_Frozen):
    developer: _Developer | None = None
    category: str | None = None
    location: str | None = None
    failure_code: str | None = None
    return_not_taken: bool = False


class _Output(_Frozen):
    value_excerpt: str | None = None


class _Terminal(_Frozen):
    kind: str | None = None
    interrupted_before_code: bool = False
    error: _StepError | None = None
    output: _Output | None = None
    execution_result: _Output | None = None
    interruption: JsonObject | None = None


class _CodeHistory(_Frozen):
    compacted_text: str = ""
    compacted_until_step_index: int | None = None


class _Crossing(_Frozen):
    step_index: int
    projected_tokens: int
    context_window: int


class _Lineage(_Frozen):
    """What the conversation lineage kept beyond the Steps themselves."""

    code_history: _CodeHistory = _CodeHistory()
    context_budget_crossings: tuple[_Crossing, ...] = ()


class _TextOutput(_Frozen):
    display: str | None = None
    total_characters: int | None = None


class _ToolCall(_Frozen):
    invocation_key: str
    parent_invocation_key: str | None = None
    tool_name: str | None = None
    name: str | None = None
    args: JsonValue = None
    result: JsonValue = None
    error: str | None = None
    source_line: int | None = None
    duration_ms: float | None = None


class _Execution(_Frozen):
    canonical_code: str | None = None
    text_output: _TextOutput | None = None
    intent_summary: str | None = None
    execution_ms: float | None = None
    tool_calls: tuple[_ToolCall, ...] = ()


class _Step(_Frozen):
    step_id: str
    run_id: str
    seq: int
    mode: str = "normal"
    started_at: float
    started_message_id: str
    terminal: _Terminal | None = None
    terminal_at: float | None = None
    terminal_message_id: str | None = None
    execution: _Execution | None = None
    work_item_ids: tuple[str, ...] = ()


class _SubmittedCall(_Frozen):
    arguments: JsonValue = None


class _Attempt(_Frozen):
    code: str
    usage: UsageMetrics | None = None


class _Completion(_Frozen):
    """What a Step's model call answered."""

    content: str | None = None
    reasoning_content: str | None = None
    finish_reason: str | None = None
    tool_calls: tuple[_SubmittedCall, ...] = ()
    usage: UsageMetrics | None = None
    prior_attempts: tuple[_Attempt, ...] = ()


class _Seq(_Frozen):
    seq: int


@dataclass(frozen=True)
class RetiredWork:
    """The native records one Context store's retired work becomes."""

    admissions: tuple[InferenceAdmission, ...]
    records: tuple[CodeRunRecord, ...]
    archive: tuple[ArchivedCodeRun, ...]
    # How each CodeRun ended, as current state reads it.
    settled: tuple[CodeRunSettlement, ...]
    # With the reason of each failed provider call.
    turns: tuple[InferenceTurnRecord, ...]
    # Every Operation a Step made other than its model calls, rewritten to
    # name its CodeRun and settled when it was open, by partition.
    operations: Mapping[str, tuple[NativeOperationRecord, ...]]
    # The model-call Operations the turns replace.
    removed_operations: frozenset[str]
    # The commands that settled what a stopped Host left open, each with the
    # Messages it committed, for the log to append in this order.
    settlements: tuple[tuple[Command, tuple[Message, ...]], ...] = ()
    # Every Run the store recorded; the conversion removes them all.
    run_ids: frozenset[RunId] = frozenset()
    # Those that had not ended: a person could still answer what they asked.
    open_run_ids: frozenset[RunId] = frozenset()


def _payloads(
    connection: sqlite3.Connection, partition: str, kind: str | None = None
) -> Iterable[tuple[str, JsonObject]]:
    rows = connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (partition,),
    )
    for key, payload in rows:
        name, _, rest = str(key).partition("\0")
        if kind is not None and (name != kind or not rest):
            continue
        record: JsonObject = json.loads(unpack_record_payload(payload))
        yield str(key), record


def _stopped(recorded: int | None = None) -> RunFailure:
    """How a Run the Host stopped ended: by its open Step, as 0.1.4 said."""

    if not recorded:
        summary, subject = _STOPPED, "This Agent"
    else:
        summary, subject = (
            f"This Step stopped after {recorded} recorded operation(s); "
            "whether its later code ran or took effect is unknown",
            "This Step",
        )
    return RunFailure(
        category=ErrorCategory.SANDBOX_FAILED,
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=stated_text_sentence(
            None, summary, FailureClause.DID_NOT_COMPLETE, subject=subject
        ),
        exit_code=1,
    )


# A Run that waited for input had ended its Inference: the next input admits
# a new one, and the Step exit that left it waiting states the end.
_SETTLED_PHASES = {
    "succeeded": InferencePhase.SUCCEEDED,
    "waiting": InferencePhase.SUCCEEDED,
    "failed": InferencePhase.FAILED,
    "cancelled": InferencePhase.CANCELLED,
    "paused": InferencePhase.PAUSED,
}


@dataclass(frozen=True)
class _Ending:
    """How a Run's Inference ended; still queued when it goes on."""

    lifecycle: InferenceLifecycle
    settlement: tuple[Command, tuple[Message, ...]] | None = None

    @property
    def found(self) -> ReleasedRunState:
        if self.settlement is not None:
            return ReleasedRunState.STOPPED
        if self.lifecycle.phase is InferencePhase.QUEUED:
            return ReleasedRunState.GOES_ON
        return ReleasedRunState.ENDED


def _ending(
    run: _Run, *, control: str | None, at: float, recorded: int | None
) -> _Ending | None:
    """How a Run's Inference ended, and the settlement that ends an open one.

    `recorded` counts the calls of the Step it left open, its model call
    aside. None when a Run that did end lacks the Message that ended it.
    """

    settled = _SETTLED_PHASES.get(run.phase)
    if settled is not None:
        if run.transition_message_id is None:
            return None
        failure = None
        if settled is InferencePhase.FAILED:
            failure = (
                _stopped()
                if run.error is None
                else RunFailure.model_validate(run.error)
            )
        return _Ending(
            InferenceLifecycle(
                phase=settled,
                terminal_message_id=MessageId(run.transition_message_id),
                settled_at=OccurredAt(run.settled_at or run.transitioned_at or at),
                failure=failure,
            )
        )
    asked = run.phase
    if asked in {"queued", "running"} and control in {"pause", "cancel"}:
        asked = "pausing" if control == "pause" else "cancelling"
    if (
        asked in {"queued", "running"}
        and run.system_recovery_restarts < run.system_recovery_ceiling
        and not _idle_maintenance(run.invocation)
    ):
        # A released build restarted it, but never an idle Maintenance round;
        # the native runtime goes on with it.
        return _Ending(InferenceLifecycle())
    phase, failure = {
        "pausing": (InferencePhase.PAUSED, None),
        "cancelling": (InferencePhase.CANCELLED, None),
    }.get(asked, (InferencePhase.FAILED, _stopped(recorded)))
    anchor = run.transition_message_id or run.admitted_message_id
    if anchor is None:
        return None
    command_id = derive_downstream_command_id(MessageId(anchor), TERMINATE_INFERENCE)
    data = InferenceTerminated(
        context_id=ContextId(run.invocation.context_id),
        inference_id=OperationId(run.invocation.operation_id),
        phase=phase,
        failure=failure,
    )
    message = Message(
        meta=MessageMeta(
            id=derive_message_id(command_id, 0),
            name=INFERENCE_TERMINATED,
            at=OccurredAt(at),
            source=_SOURCE,
        ),
        data=data,
    )
    command = Command(
        command_id=command_id,
        name=TERMINATE_INFERENCE,
        data=TerminateInference(
            **data.model_dump(),
            message_id=message.meta.id,
            occurred_at=message.meta.at,
            source=_SOURCE,
        ),
    )
    return _Ending(
        InferenceLifecycle(
            phase=phase,
            terminal_message_id=message.meta.id,
            settled_at=OccurredAt(at),
            failure=failure,
        ),
        (command, (message,)),
    )


def _original_input(run: _Run, runs: Mapping[str, _Run]) -> str | None:
    seen = {run.invocation.run_id}
    current = run
    while current.invocation.recovery_of is not None:
        ancestor = runs.get(current.invocation.recovery_of)
        if ancestor is None or ancestor.invocation.run_id in seen:
            break
        seen.add(ancestor.invocation.run_id)
        current = ancestor
    return current.invocation.input_message_id


def _claimed_command_ends(
    connection: sqlite3.Connection,
) -> dict[str, tuple[MessageId, ...]]:
    """The ends of event commands each Run was given, in the order they came."""

    ends: dict[str, tuple[MessageId, ...]] = {}
    for _key, payload in _payloads(connection, RetiredPartition.INBOX_ENTRY):
        entry = ReleasedInput.model_validate(payload)
        if (
            entry.name in CALL_END_MESSAGE_NAMES
            and entry.claimed_by is not None
            and entry.claimed_by.kind is InputClaimKind.RUN
        ):
            run_id = entry.claimed_by.consumer_id
            ends[run_id] = (*ends.get(run_id, ()), entry.message_id)
    return ends


def _admission(
    run: _Run,
    runs: Mapping[str, _Run],
    ending: _Ending,
    name: JsonObject | None,
    *,
    goal_revision: int,
    configured: _Configured,
    ends: tuple[MessageId, ...],
) -> InferenceAdmission | None:
    invocation = run.invocation
    request = invocation.input_message_id
    original = _original_input(run, runs) or request
    admitted = run.admitted_message_id or run.transition_message_id
    if request is None or original is None or admitted is None:
        return None
    return InferenceAdmission.model_validate(
        {
            "context_id": invocation.context_id,
            "origin": ContextInferenceOrigin(
                run_id=invocation.run_id,
                operation_id=invocation.operation_id,
                input_message_id=MessageId(original),
            ),
            "admission_message_id": admitted,
            "admitted_at": run.admitted_at or run.started_at,
            "request_message_id": request,
            "additional_input_ids": tuple(end for end in ends if end != original),
            "communication_origin": invocation.communication_origin,
            "model_id": run.driver.model_id or configured.model_id,
            "configuration_ref": RunConfigurationRef.model_validate(
                run.configuration_ref
            ),
            "request_flags": configured.request_flags,
            "permission_goal_epoch": run.permission_goal_epoch,
            "goal_revision": goal_revision,
            "maintenance": _idle_maintenance(invocation),
            "interaction_mode": configured.interaction_mode,
            "responsible_endpoint_id": run.responsible_endpoint_id,
            "execution_skills": run.execution_skills,
            "lifecycle": ending.lifecycle,
            "name": name,
            "at_upgrade": ending.found,
            "released_started_at": run.started_at,
        }
    )


def _idle_maintenance(invocation: _Invocation) -> bool:
    """Whether the released build ran this Run as an idle Maintenance round."""

    wake = invocation.wake_message_id
    return wake is not None and invocation.run_id == derive_intent_digest(
        "context.idle-maintenance", str(invocation.context_id), wake
    )


def _status(step: _Step) -> ArchivedCodeRunStatus:
    terminal = step.terminal
    if (
        terminal is None
        or terminal.interrupted_before_code
        or terminal.interruption is not None
    ):
        return ArchivedCodeRunStatus.INTERRUPTED
    if terminal.error is not None and terminal.error.return_not_taken:
        return ArchivedCodeRunStatus.SUCCEEDED
    return {
        "completed": ArchivedCodeRunStatus.SUCCEEDED,
        "failed": ArchivedCodeRunStatus.FAILED,
        "error": ArchivedCodeRunStatus.FAILED,
        "cancelled": ArchivedCodeRunStatus.CANCELLED,
    }.get(str(terminal.kind), ArchivedCodeRunStatus.INTERRUPTED)


def _submitted_code(completion: _Completion | None) -> str | None:
    """The code the model submitted, for a Step stopped before it recorded it."""

    for call in () if completion is None else completion.tool_calls:
        arguments = call.arguments
        code = arguments.get("code") if isinstance(arguments, dict) else None
        if isinstance(code, str) and code:
            return code
    return None


def _archived(
    step: _Step,
    completion: _Completion | None,
    lineage: _Lineage,
    summary_at: int | None,
    prompt_turn: ArchivedTurn | None,
) -> ArchivedCodeRun:
    execution = step.execution or _Execution()
    terminal = step.terminal or _Terminal()
    returned = terminal.output or terminal.execution_result
    history = lineage.code_history
    crossing = next(
        (
            item
            for item in lineage.context_budget_crossings
            if item.step_index == step.seq
        ),
        None,
    )
    output = execution.text_output or _TextOutput()
    display = output.display or ""
    error = None if step.terminal is None else step.terminal.error
    summary = (
        None if error is None or error.developer is None else error.developer.summary
    )
    return ArchivedCodeRun(
        code_run_id=step.step_id,
        status=_status(step),
        prompt_turn=prompt_turn,
        before_code=terminal.interrupted_before_code,
        code=execution.canonical_code or _submitted_code(completion),
        value=None if returned is None else returned.value_excerpt,
        stdout=display,
        stdout_omitted=max(0, (output.total_characters or 0) - len(display)),
        error=None
        if error is None
        else ArchivedCodeRunError(
            summary=summary or _STOPPED,
            category=error.category,
            location=error.location,
            failure_code=error.failure_code,
        ),
        execution_ms=execution.execution_ms,
        tool_calls=tuple(
            ArchivedToolCall(
                key=call.invocation_key,
                parent_key=call.parent_invocation_key,
                name=call.tool_name or call.name or "call",
                arguments=call.args,
                result=call.result,
                error=call.error,
                source_line=call.source_line,
                duration_ms=max(0.0, call.duration_ms or 0.0),
            )
            for call in execution.tool_calls
        ),
        reply=None if completion is None else (completion.content or None),
        reasoning=None
        if completion is None
        else (completion.reasoning_content or None),
        finish_reason=None if completion is None else completion.finish_reason,
        history_summary=history.compacted_text or None
        if step.seq == summary_at
        else None,
        context_budget=None
        if crossing is None
        else ArchivedContextBudget(
            projected_tokens=crossing.projected_tokens,
            context_window=crossing.context_window,
        ),
    )


def _ended_by(step: _Step, ending: _Ending | None) -> MessageId | None:
    """The Message that ended a Step left open: its Run's end, or the upgrade."""

    if ending is None:
        return None
    if not _run_goes_on(ending):
        return ending.lifecycle.terminal_message_id
    # Nothing ended it in the log: the history places it where it started.
    return MessageId(step.started_message_id)


def _record(
    step: _Step,
    run: _Run | None,
    *,
    seq: int,
    ended_by: MessageId | None,
    at: float,
    answered_at: float | None,
) -> CodeRunRecord:
    """The CodeRun a Step was; an open one ends with its Run's settlement.

    A Step began with its model call; its code began once the model answered.
    The CodeRun starts where its code did: the recorded execution time before
    its end, or the answer of a Step whose code recorded none. A Step that ran
    no code has no start. The time its code took is what its archive states,
    never the time between this start and its end.
    """

    title = None if step.execution is None else step.execution.intent_summary
    ended = step.terminal is not None
    settled_at = (step.terminal_at or at) if ended else at
    execution_ms = None if step.execution is None else step.execution.execution_ms
    code_began = (
        answered_at if execution_ms is None else settled_at - execution_ms / 1000
    )
    started_at = (
        None
        if code_began is None
        else OccurredAt(min(settled_at, max(step.started_at, code_began)))
    )
    return CodeRunRecord(
        seq=seq,
        code_run_id=step.step_id,
        submitted_message_id=MessageId(step.started_message_id),
        submitted_at=OccurredAt(step.started_at),
        origin=CodeRunOrigin.INFERENCE
        if step.mode == "normal"
        else CodeRunOrigin.MAINTENANCE,
        title=title[:CODE_RUN_TITLE_CHARS] if title else None,
        inference_id=None if run is None else run.invocation.operation_id,
        run_id=step.run_id,
        claim_id=MessageId(step.started_message_id),
        started_at=started_at,
        settled_message_id=(
            None
            if step.terminal_message_id is None
            else MessageId(step.terminal_message_id)
        )
        if ended
        else ended_by,
        settled_at=OccurredAt(settled_at),
        work_item_ids=step.work_item_ids,
    )


def model_call_turn(
    operation: NativeOperationRecord,
    *,
    code_run_id: str,
    run_id: str,
    inference_id: str,
    model_id: str | None,
    seq: int,
    turn: int,
) -> InferenceTurnRecord | None:
    """The Inference turn a settled model call of a Step becomes.

    Its usages are those of every provider call the request made, the failed
    ones first and in call order, with the reason each failed call ended; a
    request that failed outright has no other. None for a call never answered,
    which no provider call measured.
    """

    if operation.outcome is None:
        return None
    usages: list[UsageMetrics | None] = []
    codes: list[str] = []
    if operation.outcome is OperationOutcome.SUCCEEDED:
        completion = _completion(operation)
        if completion is None:
            return None
        for attempt in completion.prior_attempts:
            usages.append(attempt.usage)
            codes.append(attempt.code)
        usages.append(completion.usage)
        finish = completion.finish_reason or "stop"
    else:
        error = operation.error
        if error is None:
            return None
        for attempt in error.prior_attempts:
            usages.append(attempt.usage)
            codes.append(str(attempt.code))
        if error.provider_called:
            usages.append(error.usage)
            codes.append(str(error.code))
        finish = FAILED_REQUEST_FINISH_REASON
    arguments = operation.request.arguments
    driver = arguments.get("driver") if isinstance(arguments, dict) else None
    named = driver.get("model_id") if isinstance(driver, dict) else None
    return InferenceTurnRecord.model_validate(
        {
            "seq": seq,
            "message_id": operation.terminal_message_id or operation.request_message_id,
            "run_id": run_id,
            "inference_id": inference_id,
            "turn": turn,
            "requested_at": operation.requested_at,
            "completed_at": operation.terminal_at,
            "model_id": named if isinstance(named, str) and named else model_id,
            "finish_reason": finish,
            "usages": tuple(usages),
            # The reasons stand by position for the failed calls, so they are
            # kept only when each is a provider's reason; otherwise none is.
            "failure_codes": tuple(codes)
            if all(code in _PROVIDER_CODES for code in codes)
            else (),
            "code_run_id": code_run_id,
        }
    )


def _completion(operation: NativeOperationRecord) -> _Completion | None:
    """What a model call that succeeded answered."""

    value = None if operation.result is None else operation.result.value
    return _Completion.model_validate(value) if isinstance(value, dict) else None


# The calls that opened another Context. A released build ended one only when
# the goal of that Context settled, though the Step already held its Handle.
# The goal is a delegation now, which states its own end.
_OPENING_CALLS = frozenset(
    (ContextHostOperation.OPEN.value, ContextHostOperation.CREATE.value)
)


# Each call of a Step that returned, by its Step and key, and what states it.
type _Returned = Mapping[tuple[str, str | None], NativeOperationRecord]


def _returned(
    connection: sqlite3.Connection,
) -> dict[tuple[str, str | None], NativeOperationRecord]:
    return {
        (
            str(getattr(operation.origin, "step_id", "")),
            operation.request.invocation_key,
        ): operation
        for partition in _OPERATION_PARTITIONS
        for operation in (
            NativeOperationRecord.model_validate(payload)
            for _key, payload in _payloads(connection, partition)
        )
        if operation.request.name == TOOL_OUTCOME_SYSCALL
        and operation.outcome is OperationOutcome.SUCCEEDED
    }


def _as_recorded(
    operation: NativeOperationRecord, step: _Step, returned: _Returned
) -> NativeOperationRecord:
    """An open call that opened a Context, ended as its Step recorded it.

    The Message that ended the Step states the call finished, so it ends the
    Operation too and nothing is appended. A Step a kill cut off recorded
    nothing; the result of the call itself then states it.
    """

    if (
        operation.phase is not OperationPhase.EXECUTING
        or operation.request.name not in _OPENING_CALLS
    ):
        return operation
    key = operation.request.invocation_key
    if step.execution is not None and any(
        call.invocation_key == key and call.error is None
        for call in step.execution.tool_calls
    ):
        ended_by, ended_at = step.terminal_message_id, step.terminal_at
    elif (result := returned.get((step.step_id, key))) is not None:
        ended_by, ended_at = result.terminal_message_id, result.terminal_at
    else:
        return operation
    if ended_by is None or ended_at is None:
        return operation
    return NativeOperationRecord.model_validate(
        {
            **dict(operation),
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.SUCCEEDED,
            "terminal_message_id": MessageId(ended_by),
            "terminal_at": OccurredAt(ended_at),
            "result": SyscallResult(value=None),
        }
    )


def _of_code_run(
    operation: NativeOperationRecord, claim: MessageId
) -> NativeOperationRecord:
    """A call of a Step as the call of the CodeRun the Step became."""

    admission = operation.host_admission
    if isinstance(admission, WebTransferAdmission):
        # A Web transfer names what ran it in its own admission too.
        admission = admission.model_copy(
            update={"run_id": None, "step_id": None, "code_run_claim_id": claim}
        )
    return operation.model_copy(
        update={
            "origin": CodeRunOperationOrigin(claim_message_id=claim),
            "run_id": None,
            "host_admission": admission,
        }
    )


def _settle(
    operation: NativeOperationRecord, *, at: float
) -> tuple[NativeOperationRecord, tuple[Command, tuple[Message, ...]] | None]:
    """An Operation a stopped Host left open, settled as the Host would."""

    if operation.phase is OperationPhase.SETTLED:
        return operation, None
    command = settle_interrupted_operation(
        operation.model_copy(update={"authorization": None}),
        occurred_at=OccurredAt(at),
    ).command
    if command is None:
        return operation, None
    if not isinstance(command.data, RecordOperation):
        raise TypeError("An interrupted call is ended by the Command of its row")
    ((ended, settled),) = operation_stages(command.data, operation)
    return settled, (command, (ended,))


def _step_numbers(
    connection: sqlite3.Connection, steps: Iterable[_Step]
) -> dict[str, int]:
    """Each Step's number among every CodeRun of its Context."""

    seqs = sorted(
        _Seq.model_validate(payload).seq
        for _key, payload in _payloads(connection, "context.code_run", "record")
    )
    numbers = {}
    for step in steps:
        earlier = sum(1 for index, seq in enumerate(seqs) if seq - index <= step.seq)
        numbers[step.step_id] = step.seq + (
            earlier if seqs and step.seq >= seqs[0] else 0
        )
    return numbers


def read_retired_work(connection: sqlite3.Connection) -> RetiredWork | None:
    """The native records a Context store's Runs and Steps become, if any."""

    root = connection.execute(
        "SELECT scope, owner_id FROM actor_state_root WHERE singleton = 1"
    ).fetchone()
    if root is None or root[0] != "context":
        return None
    runs = {
        run.invocation.run_id: run
        for run in (
            _Run.model_validate(payload)
            for _key, payload in _payloads(connection, _LEGACY, "run")
        )
    }
    steps = sorted(
        (
            _Step.model_validate(payload)
            for _key, payload in _payloads(connection, _LEGACY, "step")
        ),
        key=lambda step: step.seq,
    )
    if not runs and not steps:
        return None
    names: dict[str, JsonObject] = {}
    for _key, payload in _payloads(connection, _LEGACY, "run_name"):
        record = payload.get("record")
        if isinstance(record, dict):
            names[str(payload.get("run_id"))] = record
    # Settlement happens when the store was last written.
    (at,) = connection.execute(
        "SELECT coalesce(max(occurred_at), 0) FROM message_log"
    ).fetchone()
    at = float(at)
    admitted = {
        key.partition("\0")[0] for key, _payload in _payloads(connection, _ADMISSIONS)
    }
    control = _pending_control(connection)
    revisions = _goal_revisions(connection)
    configurations = _configurations(connection)
    settlements: list[tuple[Command, tuple[Message, ...]]] = []
    step_by_id = {step.step_id: step for step in steps}
    models: dict[str, NativeOperationRecord] = {}
    operations: dict[str, tuple[NativeOperationRecord, ...]] = {}
    calls: dict[str, set[str]] = {}
    returned = _returned(connection)
    for partition in _OPERATION_PARTITIONS:
        kept = []
        for _key, payload in _payloads(connection, partition):
            operation = NativeOperationRecord.model_validate(payload)
            step = step_by_id.get(str(getattr(operation.origin, "step_id", "")))
            if step is None:
                settlement = None
                if isinstance(operation.origin, CodeRunOperationOrigin):
                    # The command of a firing, claimed by the firing.
                    operation, settlement = _settle(operation, at=at)
                if settlement is not None and settlement not in settlements:
                    settlements.append(settlement)
                kept.append(operation)
                continue
            if operation.request.name == _MODEL_INFER:
                models.setdefault(str(operation.operation_id), operation)
                continue
            calls.setdefault(step.step_id, set()).add(str(operation.operation_id))
            rewritten, settlement = _settle(
                _of_code_run(
                    _as_recorded(operation, step, returned),
                    MessageId(step.started_message_id),
                ),
                at=at,
            )
            if settlement is not None and settlement not in settlements:
                settlements.append(settlement)
            kept.append(rewritten)
        operations[partition] = tuple(kept)
    endings = {
        run_id: ending
        for run_id, run in runs.items()
        if (
            ending := _ending(
                run,
                control=control.get(run_id),
                at=at,
                recorded=next(
                    (
                        len(calls.get(step.step_id, ()))
                        for step in reversed(steps)
                        if step.run_id == run_id and step.terminal is None
                    ),
                    None,
                ),
            )
        )
        is not None
    }
    # A Run the native runtime already admitted is settled by it at open.
    settlements.extend(
        ending.settlement
        for run_id, ending in endings.items()
        if ending.settlement is not None
        and runs[run_id].invocation.operation_id not in admitted
    )
    completions: dict[str, _Completion] = {}
    # When the model answered with code, for each Step whose code then ran.
    answered: dict[str, float] = {}
    turns: list[InferenceTurnRecord] = []
    per_run: dict[str, int] = {}
    for operation in sorted(models.values(), key=lambda item: item.requested_at):
        step = step_by_id[str(getattr(operation.origin, "step_id", ""))]
        run = runs.get(step.run_id)
        completion = (
            _completion(operation)
            if operation.outcome is OperationOutcome.SUCCEEDED
            else None
        )
        if completion is not None:
            completions[step.step_id] = completion
            if (
                operation.terminal_at is not None
                and _submitted_code(completion) is not None
                and not (step.terminal and step.terminal.interrupted_before_code)
            ):
                answered[step.step_id] = float(operation.terminal_at)
        turn = (
            None
            if run is None
            else model_call_turn(
                operation,
                code_run_id=step.step_id,
                run_id=step.run_id,
                inference_id=run.invocation.operation_id,
                model_id=run.driver.model_id,
                seq=len(turns),
                turn=per_run.get(step.run_id, 0),
            )
        )
        if turn is not None:
            turns.append(turn)
            per_run[step.run_id] = per_run.get(step.run_id, 0) + 1
    numbers = _step_numbers(connection, steps)
    turn_of = {str(turn.code_run_id): turn.message_id for turn in turns}
    records = tuple(
        _record(
            step,
            runs.get(step.run_id),
            seq=numbers[step.step_id],
            ended_by=_ended_by(step, endings.get(step.run_id)),
            at=at,
            answered_at=answered.get(step.step_id),
        ).model_copy(update={"turn_message_id": turn_of.get(step.step_id)})
        for step in steps
    )
    lineage = next(
        (
            _Lineage.model_validate(payload)
            for _key, payload in _payloads(connection, _LEGACY, "conversation")
        ),
        _Lineage(),
    )
    # The summary is kept on the last Step it covers that the store still holds.
    through = lineage.code_history.compacted_until_step_index
    summary_at = max(
        (step.seq for step in steps if through is not None and step.seq <= through),
        default=None,
    )
    prompts = {}
    for (frame,) in connection.execute(
        "SELECT data_json FROM message_log WHERE name = 'syscall.requested' ORDER BY seq"
    ):
        prompt = json.loads(decode_payload_bytes(frame)).get("prompt")
        if prompt is not None:
            prompts[prompt["step_id"]] = ArchivedTurn.model_validate(prompt["turn"])
    archive = tuple(
        _archived(
            step,
            completions.get(step.step_id),
            lineage,
            summary_at,
            prompts.get(step.step_id),
        )
        for step in steps
    )
    ends = _claimed_command_ends(connection)
    controls = _control_revisions(connection)
    return RetiredWork(
        admissions=tuple(
            admission
            for run_id, run in runs.items()
            if run.invocation.operation_id not in admitted
            and run_id in endings
            and (
                admission := _admission(
                    run,
                    runs,
                    endings[run_id],
                    names.get(run_id),
                    goal_revision=revisions(run),
                    configured=configurations(run),
                    ends=ends.get(run_id, ()),
                )
            )
            is not None
        ),
        records=records,
        archive=archive,
        settled=tuple(
            _settled(
                record,
                archived,
                context_id=ContextId(str(root[1])),
                control_revision=controls(record.claim_id),
                goes_on=_run_goes_on(endings.get(step.run_id)),
            )
            for step, record, archived in zip(steps, records, archive, strict=True)
        ),
        turns=tuple(turns),
        operations=operations,
        removed_operations=frozenset(models),
        settlements=tuple(settlements),
        run_ids=frozenset(RunId(run_id) for run_id in runs),
        open_run_ids=frozenset(
            RunId(run_id)
            for run_id, ending in endings.items()
            if runs[run_id].phase == "waiting"
            or ending.lifecycle.phase in {InferencePhase.QUEUED, InferencePhase.PAUSED}
        ),
    )


def _run_goes_on(ending: _Ending | None) -> bool:
    return ending is not None and ending.lifecycle.phase is InferencePhase.QUEUED


def _settled(
    record: CodeRunRecord,
    archived: ArchivedCodeRun,
    *,
    context_id: ContextId,
    control_revision: int,
    goes_on: bool,
) -> CodeRunSettlement:
    """How a converted CodeRun ended, as every reader of a settlement reads it.

    It wakes nothing: the Step's end was read when it happened, and the open
    Inference of a Step the upgrade interrupted reads it at its next turn.
    """

    if record.claim_id is None:
        raise ValueError("A converted CodeRun names the Step start that claimed it")
    return CodeRunSettlement(
        claim=CodeRunClaim(
            code_run_id=record.code_run_id,
            context_id=context_id,
            claim_id=record.claim_id,
            control_revision=control_revision,
        ),
        outcome=CodeRunOutcome(archived.status.value),
        detail=_how_it_stopped(archived, goes_on=goes_on),
        value_excerpt=archived.value,
        stdout_tail=_output_tail(archived),
        wakes=False,
    )


def _how_it_stopped(archived: ArchivedCodeRun, *, goes_on: bool) -> str:
    if archived.before_code:
        return _NOTHING_RAN
    if archived.error is not None:
        return archived.error.summary
    if archived.status is not ArchivedCodeRunStatus.INTERRUPTED:
        return ""
    return _HOST_STOPPED if goes_on else _PARTLY_RAN


def _output_tail(archived: ArchivedCodeRun) -> str:
    """Both ends of what the code printed, within the room of a settlement."""

    if len(archived.stdout) <= OUTPUT_TAIL_CHARS:
        return archived.stdout
    where = read_whole(archived.code_run_id)
    mark = len(omission_line(len(archived.stdout), where)) + len("\n\n\n\n")
    return fold_text(
        archived.stdout, limit=OUTPUT_TAIL_CHARS - mark, keep=Keep.BOTH, where=where
    ).text


def _goal_revisions(connection: sqlite3.Connection) -> Callable[[_Run], int]:
    """How often the instructions had been replaced when a Run was admitted.

    A released fact that replaced them names the text it replaced, under
    `previous_goal`; the Context reads its revision as their count.
    """

    replaced = [
        int(seq)
        for seq, data in connection.execute(
            "SELECT seq, data_json FROM message_log WHERE name = ? ORDER BY seq",
            ("context.metadata_changed",),
        )
        if _replaces_instructions(json.loads(decode_payload_bytes(data)))
    ]

    def revision(run: _Run) -> int:
        at = _position_of(
            connection, run.admitted_message_id or run.transition_message_id
        )
        if at is None:
            # The log holds no admission of it: it works under the
            # instructions in force now, as a restart of the release ran it.
            return len(replaced)
        return bisect_left(replaced, at)

    return revision


def _control_revisions(
    connection: sqlite3.Connection,
) -> Callable[[MessageId | None], int]:
    """How often a person had controlled the Context when a Step started."""

    controlled = [
        int(seq)
        for (seq,) in connection.execute(
            "SELECT seq FROM message_log WHERE name = ? ORDER BY seq",
            ("context.controlled",),
        )
    ]

    def revision(started: MessageId | None) -> int:
        at = _position_of(connection, started)
        # A start the log does not hold counts as before every control, so a
        # cancel of the release still ends what its code asked for.
        return 0 if at is None else bisect_left(controlled, at)

    return revision


@dataclass(frozen=True)
class _Configured:
    """What a released Run's configuration says about how it may act."""

    interaction_mode: str | None
    request_flags: JsonObject
    model_id: str | None = None


def _configurations(connection: sqlite3.Connection) -> Callable[[_Run], _Configured]:
    """How each released Run's Inferences were admitted.

    A Run whose configuration states no mode is interactive, and only a
    sandbox or approval set on the Context itself is its own, as a Run is read
    after a restart. A Run whose driver names no model runs on the default
    its configuration names. A Run whose configuration the store does not
    hold states no mode and asks for the narrowest flags.
    """

    stored = {key: record for key, record in _payloads(connection, _RUN_CONFIGURATION)}
    parts = {
        key: record.get("value")
        for key, record in _payloads(connection, _CONFIGURATION_PART)
    }

    def field(record: JsonObject, name: str) -> JsonValue:
        if "reference" not in record:
            return record.get(name)
        fields = record.get("fields")
        named = record.get("parts")
        if isinstance(fields, dict) and name in fields:
            return fields[name]
        if isinstance(named, dict) and isinstance(named.get(name), str):
            return parts.get(str(named[name]))
        return None

    def configured(run: _Run) -> _Configured:
        record = stored.get(str(run.configuration_ref.get("sha256")))
        if record is None:
            return _Configured(None, _NARROWEST_FLAGS)
        settings = field(record, "settings")
        origins = field(record, "setting_origins")
        if not isinstance(settings, dict) or not isinstance(origins, list):
            raise ValueError("A released Run configuration states its settings")
        own = {
            str(item["name"])
            for item in origins
            if isinstance(item, dict) and item.get("scope") == "context"
        }
        mode = settings.get("interaction_mode")
        model = settings.get("default_model_id")
        return _Configured(
            str(mode) if isinstance(mode, str) else "interactive",
            {
                name: settings.get(name) if name in own else None
                for name in ("sandbox", "approval")
            },
            model_id=model if isinstance(model, str) and model else None,
        )

    return configured


def _replaces_instructions(payload: object) -> bool:
    return isinstance(payload, dict) and (
        payload.get("previous_goal") is not None
        or payload.get("previous_instructions") is not None
    )


def _pending_control(connection: sqlite3.Connection) -> dict[str, str]:
    """The pause or cancel an operator asked of a Run, by Run."""

    for _key, payload in _payloads(connection, "context.metadata"):
        record = payload.get("record", payload)
        if not isinstance(record, dict):
            continue
        execution = record.get("control_execution_id")
        action = record.get("control_action")
        if execution is not None and action in {"pause", "cancel"}:
            return {str(execution): str(action)}
    return {}


# The legacy kinds the native records and the archive replace, with the
# conversation lineage that numbered and chained the Steps.
_CONVERTED_KINDS = (
    "run",
    "step",
    "current_step",
    "step_prompt",
    "prompt_definition",
    "conversation",
    "run_name",
)


def convert_retired_work(connection: sqlite3.Connection) -> None:
    """Store a Context's Runs and Steps as native records and their archive.

    Every log row stays as it was, at its position. The terminal facts that
    settle what the stopped Host left open are appended after them, in this
    transaction; work that had ended, or whose end a stored Message states,
    appends none.
    """

    work = read_retired_work(connection)
    if work is None:
        return
    position = append_settlements(connection, work.settlements)
    write_retired(
        connection,
        RetiredPartition.INFERENCE_ADMISSION,
        [(str(item.origin.operation_id), item, position) for item in work.admissions],
    )
    write_retired(
        connection,
        RetiredPartition.INFERENCE_TURN,
        [(str(item.message_id), item, position) for item in work.turns],
    )
    write_retired(
        connection,
        RetiredPartition.CODE_RUN_RECORD,
        [(str(item.code_run_id), item, position) for item in work.records],
    )
    settled = _commit_namespace_head(connection, work.settled, position=position)
    write_retired(
        connection,
        RetiredPartition.CODE_RUN_SETTLED,
        [(str(item.claim.code_run_id), item, position) for item in settled],
    )
    write_retired(
        connection,
        RetiredPartition.CODE_RUN_ARCHIVE,
        [(str(item.code_run_id), item, position) for item in work.archive],
    )
    given = give_open_requests_to_context(connection, work.open_run_ids)
    for partition, kept in work.operations.items():
        _rewrite_operations(
            connection,
            partition,
            {
                str(operation.operation_id): waiting_on_none(operation, given)
                for operation in kept
                # Only Operations still open are current ones.
                if partition != _CURRENT_OPERATIONS
                or operation.phase is not OperationPhase.SETTLED
            },
            position=position,
        )
    inference_of = {
        item.origin.run_id: item.origin.operation_id
        for item in work.admissions
        if item.origin.run_id is not None
    }
    _rewrite_typed(
        connection,
        RetiredPartition.EVENT_SUBSCRIPTION,
        EventSubscriptionRecord,
        lambda record: _subscribed_by_context(record, work.run_ids),
        position=position,
    )
    _rewrite_typed(
        connection,
        RetiredPartition.METADATA,
        ContextMetadata,
        lambda record: _control_of_inference(record, inference_of),
        position=position,
    )
    connection.executemany(
        "DELETE FROM actor_state_record WHERE partition = ? AND record_key = ?",
        [
            (_LEGACY, key)
            for (key,) in connection.execute(
                "SELECT record_key FROM actor_state_record WHERE partition = ?",
                (_LEGACY,),
            ).fetchall()
            if str(key).partition("\0")[0] in _CONVERTED_KINDS
        ],
    )
    # The merged legacy partition stays in the catalog, empty or not.
    _recount(connection, _LEGACY, required=True)


def _position_of(
    connection: sqlite3.Connection, message_id: str | None
) -> LogPosition | None:
    found = connection.execute(
        "SELECT seq FROM message_log WHERE message_id = ?", (message_id,)
    ).fetchone()
    return None if found is None else LogPosition(int(found[0]))


def _commit_namespace_head(
    connection: sqlite3.Connection,
    settled: tuple[CodeRunSettlement, ...],
    *,
    position: int,
) -> tuple[CodeRunSettlement, ...]:
    """Name the Step whose namespace the Context holds by its CodeRun.

    The CodeRun that Step became commits the generation, with no predecessor,
    as the start of its lineage, under a manifest that names it as the owner.
    A generation the store does not have beside it keeps its released name:
    the first code is told that its namespace could not be read.
    """

    directory = store_directory(connection)

    partition = RetiredPartition.NAMESPACE_HEAD
    rows = connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record WHERE partition = ?",
        (partition,),
    ).fetchall()
    for key, stored in rows:
        head = decode_retired(NamespaceLineageEntry, stored)
        if head.step_id is None:
            continue
        index = next(
            (
                index
                for index, item in enumerate(settled)
                if str(item.claim.code_run_id) == str(head.step_id)
            ),
            None,
        )
        if index is None or settled[index].outcome is CodeRunOutcome.INTERRUPTED:
            raise ValueError("A namespace head names a Step that ended in its process")
        claim = settled[index].claim
        generation = (
            give_generation_to_code_run(
                directory, claim.context_id, head.generation, claim.claim_id
            )
            or head.generation
        )
        text, digest = captured_payload(
            NamespaceLineageEntry(
                code_run_claim_id=claim.claim_id, generation=generation
            )
        )
        connection.execute(
            "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ?, "
            "last_changed_position = ? WHERE partition = ? AND record_key = ?",
            (pack_record_payload(text), digest, position, partition, key),
        )
        connection.execute(
            "UPDATE actor_state_partition SET last_changed_position = "
            "max(last_changed_position, ?) WHERE partition = ?",
            (position, partition),
        )
        committed = settled[index].model_copy(
            update={
                "namespace_commit": NamespaceGenerationCommit(
                    generation=generation, predecessor=None
                )
            }
        )
        settled = (*settled[:index], committed, *settled[index + 1 :])
    return settled


def _subscribed_by_context(
    record: EventSubscriptionRecord, runs: frozenset[RunId]
) -> EventSubscriptionRecord:
    """A subscription a released Run registered, as the Context's own.

    The Run is an ended Inference now, or gone; the subscription goes on
    observing the Context's folders, as one code registers does.
    """

    subscription = record.subscription
    if subscription.registered_by_run_id not in runs:
        return record
    return record.model_copy(
        update={
            "subscription": subscription.model_copy(
                update={"registered_by_run_id": None}
            )
        }
    )


def _control_of_inference(
    record: ContextMetadata, inference_of: Mapping[RunId, OperationId]
) -> ContextMetadata:
    """A pause or cancel a person asked of a Run, aimed at its Inference."""

    run_id = record.control_execution_id
    if run_id is None or run_id not in inference_of:
        return record
    return record.model_copy(
        update={
            "control_execution_id": None,
            "control_inference_id": inference_of[run_id],
        }
    )


def _rewrite_typed[PayloadT: BaseModel](
    connection: sqlite3.Connection,
    partition: RetiredPartition,
    model: type[PayloadT],
    rewrite: Callable[[PayloadT], PayloadT],
    *,
    position: int,
) -> None:
    """Rewrite each record of a retired partition that changes."""

    for key, stored in connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record WHERE partition = ?",
        (partition,),
    ).fetchall():
        before = decode_retired(model, stored)
        after = rewrite(before)
        if after is before:
            continue
        text, digest = captured_payload(after)
        connection.execute(
            "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ?, "
            "last_changed_position = ? WHERE partition = ? AND record_key = ?",
            (pack_record_payload(text), digest, position, partition, key),
        )
        connection.execute(
            "UPDATE actor_state_partition SET last_changed_position = "
            "max(last_changed_position, ?) WHERE partition = ?",
            (position, partition),
        )


def append_settlements(
    connection: sqlite3.Connection,
    settlements: Iterable[tuple[Command, tuple[Message, ...]]],
) -> int:
    """Append each settlement's Messages to the log; the log's last position."""

    for command, messages in settlements:
        fingerprint = hash_command_fingerprint(
            name=command.name,
            content=default_fingerprint_projector(type(command.data))
            .project_input(command.data)
            .model_dump(mode="json"),
        )
        connection.executemany(
            "INSERT INTO message_log (command_id, command_name, "
            "command_fingerprint, batch_index, batch_size, message_id, name, "
            "source, occurred_at, reply_to, caused_by, schema_version, data_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    command.command_id,
                    command.name,
                    fingerprint,
                    index,
                    len(messages),
                    message.meta.id,
                    message.meta.name,
                    message.meta.source.model_dump_json(),
                    message.meta.at,
                    message.meta.reply_to,
                    message.meta.caused_by,
                    context_message_version(message.meta.name),
                    encode_payload_bytes(encode_message_payload(message)),
                )
                for index, message in enumerate(messages)
            ],
        )
    (position,) = connection.execute(
        "SELECT coalesce(max(seq), 0) FROM message_log"
    ).fetchone()
    # The current state is the state after the appended facts.
    connection.execute(
        "UPDATE actor_state_root SET position = ? WHERE singleton = 1", (position,)
    )
    return int(position)


def _rewrite_operations(
    connection: sqlite3.Connection,
    partition: str,
    kept: Mapping[str, NativeOperationRecord],
    *,
    position: int,
) -> None:
    """Keep these Operations of a partition, rewritten, and drop the rest.

    The kept records close up behind a dropped one: the current reader
    plans a partition's writes by each record's place in it.
    """

    rows = connection.execute(
        "SELECT record_key, payload_json, ordinal FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (partition,),
    ).fetchall()
    held = 0
    for key, stored, ordinal in rows:
        payload = unpack_record_payload(stored)
        operation_id = str(json.loads(payload)["operation_id"])
        operation = kept.get(operation_id)
        if operation is None:
            connection.execute(
                "DELETE FROM actor_state_record WHERE partition = ? AND record_key = ?",
                (partition, key),
            )
            continue
        if ordinal != held:
            connection.execute(
                "UPDATE actor_state_record SET ordinal = ?, last_changed_position = ? "
                "WHERE partition = ? AND record_key = ?",
                (held, position, partition, key),
            )
        held += 1
        text, digest = captured_payload(operation)
        if text == payload:
            continue
        connection.execute(
            "UPDATE actor_state_record SET payload_json = ?, payload_sha256 = ?, "
            "last_changed_position = ? WHERE partition = ? AND record_key = ?",
            (pack_record_payload(text), digest, position, partition, key),
        )
    _recount(connection, partition, position=position)


def _recount(
    connection: sqlite3.Connection,
    partition: str,
    *,
    position: int | None = None,
    required: bool = False,
) -> None:
    """Restate a partition's record count; drop an empty one not required."""

    (count,) = connection.execute(
        "SELECT count(*) FROM actor_state_record WHERE partition = ?", (partition,)
    ).fetchone()
    if not count and not required:
        drop_retired(connection, partition)
        return
    connection.execute(
        "UPDATE actor_state_partition SET record_count = ?, "
        "last_changed_position = max(last_changed_position, ?) WHERE partition = ?",
        (count, position or 0, partition),
    )


__all__ = [
    "RetiredWork",
    "append_settlements",
    "convert_retired_work",
    "model_call_turn",
    "read_retired_work",
]
