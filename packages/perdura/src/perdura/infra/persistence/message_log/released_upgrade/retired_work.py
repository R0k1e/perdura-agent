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

What a stopped Host left open is settled here, by the rules the Host applied
when it opened such a store: an operator's pause or cancel ends its Run
paused or cancelled; a pausing Run ends paused and a cancelling one cancelled;
any other open Run fails as stopped before it finished, with its input left
for the Context to answer; an open Step is interrupted; an Operation that had
not started is cancelled, and one that had started ends with its outcome
unknown. The log keeps its rows; the settlement time is the latest time the
store records.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.sandbox_policy import NO_REQUEST_FLAGS
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.provider import ProviderErrorCode
from perdura.kernel.context.archived_code_run import (
    ArchivedCodeRun,
    ArchivedCodeRunError,
    ArchivedCodeRunStatus,
    ArchivedToolCall,
)
from perdura.kernel.context.code_run_state import (
    CODE_RUN_TITLE_CHARS,
    CodeRunOrigin,
    CodeRunRecord,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.configuration_reference import RunConfigurationRef
from perdura.kernel.context.inference_admission import (
    INFERENCE_TERMINATED,
    TERMINATE_INFERENCE,
    InferenceTerminated,
)
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.syscall.commands import (
    RecordSyscallCancelled,
    decide_record_cancelled,
    decide_record_outcome_unknown,
)
from perdura.kernel.syscall.interrupted_operation_recovery import (
    settle_interrupted_operation,
)
from perdura.kernel.syscall.messages import reduce_syscall_message
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict

from ..record_payload import unpack_record_payload

_LEGACY = "context.legacy_execution"
_OPERATION_PARTITIONS = ("context.operation", "context.operation_history")
_MODEL_INFER = "model.infer"
_ADMISSIONS = "context.inference_admission"
_PROVIDER_CODES = frozenset(code.value for code in ProviderErrorCode)
_STOPPED = "Execution stopped before it finished"
FAILED_REQUEST_FINISH_REASON = "error"
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context-execution"),
)


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class _Origin(_Frozen):
    channel_id: str | None = None
    message_id: str
    source_context_id: str | None = None


class _Invocation(_Frozen):
    run_id: str
    operation_id: str
    context_id: str
    communication_origin: dict[str, Any] | None = None
    wake_message_id: str | None = None
    recovery_of: str | None = None

    @property
    def input_message_id(self) -> str | None:
        origin = self.communication_origin
        return self.wake_message_id if origin is None else origin.get("message_id")


class _Run(_Frozen):
    invocation: _Invocation
    phase: str
    admitted_at: float | None = None
    admitted_message_id: str | None = None
    started_at: float | None = None
    settled_at: float | None = None
    transition_message_id: str | None = None
    transitioned_at: float | None = None
    configuration_ref: dict[str, Any]
    error: dict[str, Any] | None = None
    pause_requested: bool = False
    cancellation_reason: str | None = None
    permission_goal_epoch: int = 0
    responsible_endpoint_id: str
    execution_skills: tuple[dict[str, Any], ...] = ()
    driver: dict[str, Any] = {}


class _Step(_Frozen):
    step_id: str
    run_id: str
    seq: int
    mode: str = "normal"
    started_at: float
    started_message_id: str
    terminal: dict[str, Any] | None = None
    terminal_at: float | None = None
    terminal_message_id: str | None = None
    execution: dict[str, Any] | None = None
    work_item_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RetiredWork:
    """The native records one Context store's retired work becomes."""

    admissions: tuple[InferenceAdmission, ...]
    records: tuple[CodeRunRecord, ...]
    archive: tuple[ArchivedCodeRun, ...]
    # Turn records in the shape of `InferenceTurnRecord`, with the reason of
    # each failed provider call (`failure_codes`).
    turns: tuple[dict[str, Any], ...]
    # Every Operation a Step made other than its model calls, rewritten to
    # name its CodeRun and settled when it was open, by partition.
    operations: Mapping[str, tuple[NativeOperationRecord, ...]]
    # The model-call Operations the turns replace.
    removed_operations: frozenset[str]
    # The commands that settled what a stopped Host left open, each with the
    # Messages it committed, for the log to append in this order.
    settlements: tuple[tuple[Command, tuple[Message, ...]], ...] = ()


def _payloads(
    connection: sqlite3.Connection, partition: str, kind: str | None = None
) -> Iterable[tuple[str, dict[str, Any]]]:
    rows = connection.execute(
        "SELECT record_key, payload_json FROM actor_state_record "
        "WHERE partition = ? ORDER BY ordinal",
        (partition,),
    )
    for key, payload in rows:
        name, _, rest = str(key).partition("\0")
        if kind is not None and (name != kind or not rest):
            continue
        yield str(key), json.loads(unpack_record_payload(payload))


def _stopped() -> RunFailure:
    return RunFailure(
        category=ErrorCategory.SANDBOX_FAILED,
        developer=DeveloperDiagnostic(summary=_STOPPED),
        agent_sentence=stated_text_sentence(
            None, _STOPPED, FailureClause.DID_NOT_COMPLETE, subject="This Agent"
        ),
        exit_code=1,
    )


_SETTLED_PHASES = {
    "succeeded": InferencePhase.SUCCEEDED,
    "failed": InferencePhase.FAILED,
    "cancelled": InferencePhase.CANCELLED,
    "paused": InferencePhase.PAUSED,
}


@dataclass(frozen=True)
class _Ending:
    lifecycle: InferenceLifecycle
    settlement: tuple[Command, tuple[Message, ...]] | None = None


def _ending(run: _Run, *, control: str | None, at: float) -> _Ending | None:
    """How a Run's Inference ended, and the settlement that ends an open one.

    None when a Run that did end lacks the Message that ended it.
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
    if asked in {"queued", "running", "waiting"} and control in {"pause", "cancel"}:
        asked = "pausing" if control == "pause" else "cancelling"
    phase, failure = {
        "pausing": (InferencePhase.PAUSED, None),
        "cancelling": (InferencePhase.CANCELLED, None),
    }.get(asked, (InferencePhase.FAILED, _stopped()))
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
    command = Command(command_id=command_id, name=TERMINATE_INFERENCE, data=data)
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


def _admission(
    run: _Run, runs: Mapping[str, _Run], ending: _Ending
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
            "communication_origin": invocation.communication_origin,
            "model_id": run.driver.get("model_id"),
            "configuration_ref": RunConfigurationRef.model_validate(
                run.configuration_ref
            ),
            "request_flags": NO_REQUEST_FLAGS,
            "permission_goal_epoch": run.permission_goal_epoch,
            "goal_revision": 0,
            "responsible_endpoint_id": run.responsible_endpoint_id,
            "execution_skills": run.execution_skills,
            "lifecycle": ending.lifecycle,
        }
    )


def _status(step: _Step) -> ArchivedCodeRunStatus:
    terminal = step.terminal
    if terminal is None or terminal.get("interrupted_before_code"):
        return ArchivedCodeRunStatus.INTERRUPTED
    error = terminal.get("error") or {}
    if error.get("return_not_taken"):
        return ArchivedCodeRunStatus.SUCCEEDED
    return {
        "completed": ArchivedCodeRunStatus.SUCCEEDED,
        "failed": ArchivedCodeRunStatus.FAILED,
        "error": ArchivedCodeRunStatus.FAILED,
        "cancelled": ArchivedCodeRunStatus.CANCELLED,
    }.get(str(terminal.get("kind")), ArchivedCodeRunStatus.INTERRUPTED)


def _submitted_code(completion: Mapping[str, Any] | None) -> str | None:
    """The code the model submitted, for a Step stopped before it recorded it."""

    for call in (completion or {}).get("tool_calls") or ():
        code = (call.get("arguments") or {}).get("code")
        if isinstance(code, str) and code:
            return code
    return None


def _archived(step: _Step, completion: Mapping[str, Any] | None) -> ArchivedCodeRun:
    execution = step.execution or {}
    output = execution.get("text_output") or {}
    display = str(output.get("display") or "")
    error = (step.terminal or {}).get("error")
    return ArchivedCodeRun(
        code_run_id=step.step_id,
        status=_status(step),
        code=execution.get("canonical_code") or _submitted_code(completion),
        stdout=display,
        stdout_omitted=max(0, int(output.get("total_characters") or 0) - len(display)),
        error=None
        if not error
        else ArchivedCodeRunError(
            summary=str((error.get("developer") or {}).get("summary") or _STOPPED),
            category=error.get("category"),
            location=error.get("location"),
            failure_code=error.get("failure_code"),
        ),
        execution_ms=execution.get("execution_ms"),
        tool_calls=tuple(
            ArchivedToolCall(
                key=str(call["invocation_key"]),
                parent_key=call.get("parent_invocation_key"),
                name=str(call.get("tool_name") or call.get("name") or "call"),
                arguments=call.get("args"),
                result=call.get("result"),
                error=call.get("error"),
                source_line=call.get("source_line"),
                duration_ms=max(0.0, float(call.get("duration_ms") or 0.0)),
            )
            for call in execution.get("tool_calls") or ()
        ),
        reply=None if completion is None else (completion.get("content") or None),
        finish_reason=None if completion is None else completion.get("finish_reason"),
    )


def _record(
    step: _Step, run: _Run | None, *, seq: int, ended_by: MessageId | None, at: float
) -> CodeRunRecord:
    """The CodeRun a Step was; an open one ends with its Run's settlement."""

    execution = step.execution or {}
    title = execution.get("intent_summary") or None
    ended = step.terminal is not None
    return CodeRunRecord(
        seq=seq,
        code_run_id=step.step_id,
        submitted_message_id=MessageId(step.started_message_id),
        submitted_at=OccurredAt(step.started_at),
        origin=CodeRunOrigin.INFERENCE
        if step.mode == "normal"
        else CodeRunOrigin.MAINTENANCE,
        title=None if title is None else str(title)[:CODE_RUN_TITLE_CHARS],
        inference_id=None if run is None else run.invocation.operation_id,
        run_id=step.run_id,
        claim_id=MessageId(step.started_message_id),
        started_at=OccurredAt(step.started_at),
        settled_message_id=(
            None
            if step.terminal_message_id is None
            else MessageId(step.terminal_message_id)
        )
        if ended
        else ended_by,
        settled_at=OccurredAt(step.terminal_at or at) if ended else OccurredAt(at),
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
) -> dict[str, Any] | None:
    """The Inference turn a settled model call of a Step becomes.

    Its usages are those of every provider call the request made, the failed
    ones first and in call order, with the reason each failed call ended; a
    request that failed outright has no other. The reasons go to the turn's
    `failure_codes` once the turn record keeps them. None for a call never answered,
    which no provider call measured.
    """

    if operation.outcome is None:
        return None
    usages: list[Any] = []
    codes: list[str] = []
    if operation.outcome is OperationOutcome.SUCCEEDED:
        completion = None if operation.result is None else operation.result.value
        if not isinstance(completion, dict):
            return None
        for attempt in completion.get("prior_attempts") or ():
            usages.append(attempt.get("usage"))
            codes.append(str(attempt["code"]))
        usages.append(completion.get("usage"))
        finish = str(completion.get("finish_reason") or "stop")
    else:
        error = operation.error
        if error is None:
            return None
        for attempt in error.prior_attempts:
            usages.append(
                None if attempt.usage is None else attempt.usage.model_dump(mode="json")
            )
            codes.append(str(attempt.code))
        if error.provider_called:
            usages.append(
                None if error.usage is None else error.usage.model_dump(mode="json")
            )
            codes.append(str(error.code))
        finish = FAILED_REQUEST_FINISH_REASON
    arguments = operation.request.arguments
    driver = arguments.get("driver") if isinstance(arguments, dict) else None
    named = driver.get("model_id") if isinstance(driver, dict) else None
    return {
        "seq": seq,
        "message_id": str(
            operation.terminal_message_id or operation.request_message_id
        ),
        "run_id": run_id,
        "inference_id": inference_id,
        "turn": turn,
        "requested_at": operation.requested_at,
        "completed_at": operation.terminal_at,
        "model_id": named if isinstance(named, str) and named else model_id,
        "finish_reason": finish,
        "usages": usages,
        # The reasons stand by position for the failed calls, so they are kept
        # only when each is a provider's reason; otherwise none is known.
        **(
            {"failure_codes": codes}
            if codes and all(code in _PROVIDER_CODES for code in codes)
            else {}
        ),
        "code_run_id": code_run_id,
    }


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
    state = NativeOperationState(operations=(operation,))
    decide = (
        decide_record_cancelled
        if isinstance(command.data, RecordSyscallCancelled)
        else decide_record_outcome_unknown
    )
    messages = decide(command.data, state)
    for message in messages:
        state = reduce_syscall_message(state, message)
    return state.require(operation.operation_id), (command, messages)


def _step_numbers(
    connection: sqlite3.Connection, steps: Iterable[_Step]
) -> dict[str, int]:
    """Each Step's number among every CodeRun of its Context."""

    seqs = sorted(
        int(payload["seq"])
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
        "SELECT scope FROM actor_state_root WHERE singleton = 1"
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
    # Settlement happens when the store was last written.
    (at,) = connection.execute(
        "SELECT coalesce(max(occurred_at), 0) FROM message_log"
    ).fetchone()
    at = float(at)
    admitted = {
        key.partition("\0")[0] for key, _payload in _payloads(connection, _ADMISSIONS)
    }
    control = _pending_control(connection)
    settlements: list[tuple[Command, tuple[Message, ...]]] = []
    step_by_id = {step.step_id: step for step in steps}
    models: dict[str, NativeOperationRecord] = {}
    operations: dict[str, tuple[NativeOperationRecord, ...]] = {}
    for partition in _OPERATION_PARTITIONS:
        kept = []
        for _key, payload in _payloads(connection, partition):
            operation = NativeOperationRecord.model_validate(payload)
            step = step_by_id.get(str(getattr(operation.origin, "step_id", "")))
            if step is None:
                kept.append(operation)
                continue
            if operation.request.name == _MODEL_INFER:
                models.setdefault(str(operation.operation_id), operation)
                continue
            rewritten, settlement = _settle(
                operation.model_copy(
                    update={
                        "origin": CodeRunOperationOrigin(
                            claim_message_id=MessageId(step.started_message_id)
                        ),
                        "run_id": None,
                    }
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
        if (ending := _ending(run, control=control.get(run_id), at=at)) is not None
    }
    settlements.extend(
        ending.settlement
        for ending in endings.values()
        if ending.settlement is not None
    )
    completions: dict[str, Mapping[str, Any]] = {}
    turns: list[dict[str, Any]] = []
    per_run: dict[str, int] = {}
    for operation in sorted(models.values(), key=lambda item: item.requested_at):
        step = step_by_id[str(getattr(operation.origin, "step_id", ""))]
        run = runs.get(step.run_id)
        if (
            operation.outcome is OperationOutcome.SUCCEEDED
            and operation.result is not None
            and isinstance(operation.result.value, dict)
        ):
            completions[step.step_id] = operation.result.value
        turn = (
            None
            if run is None
            else model_call_turn(
                operation,
                code_run_id=step.step_id,
                run_id=step.run_id,
                inference_id=run.invocation.operation_id,
                model_id=run.driver.get("model_id"),
                seq=len(turns),
                turn=per_run.get(step.run_id, 0),
            )
        )
        if turn is not None:
            turns.append(turn)
            per_run[step.run_id] = per_run.get(step.run_id, 0) + 1
    numbers = _step_numbers(connection, steps)
    return RetiredWork(
        admissions=tuple(
            admission
            for run_id, run in runs.items()
            if run.invocation.operation_id not in admitted
            and run_id in endings
            and (admission := _admission(run, runs, endings[run_id])) is not None
        ),
        records=tuple(
            _record(
                step,
                runs.get(step.run_id),
                seq=numbers[step.step_id],
                ended_by=None
                if step.run_id not in endings
                else endings[step.run_id].lifecycle.terminal_message_id,
                at=at,
            )
            for step in steps
        ),
        archive=tuple(_archived(step, completions.get(step.step_id)) for step in steps),
        turns=tuple(turns),
        operations=operations,
        removed_operations=frozenset(models),
        settlements=tuple(settlements),
    )


def _pending_control(connection: sqlite3.Connection) -> dict[str, str]:
    """The pause or cancel an operator asked of a Run, by Run."""

    for _key, payload in _payloads(connection, "context.metadata"):
        record = payload.get("record", payload)
        execution = record.get("control_execution_id")
        action = record.get("control_action")
        if execution is not None and action in {"pause", "cancel"}:
            return {str(execution): str(action)}
    return {}


__all__ = ["RetiredWork", "model_call_turn", "read_retired_work"]
