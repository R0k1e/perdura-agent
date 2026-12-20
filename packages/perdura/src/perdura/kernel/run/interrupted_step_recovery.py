"""Deterministic fail-forward Commands for Steps interrupted by runtime loss."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.execution.agent_failure import (
    CallOutcome,
    FailureClause,
    call_label,
    call_outcome_sentence,
    stated_text_sentence,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.execution_identity import (
    derive_step_exit_command_id,
    derive_step_terminal_message_id,
)
from perdura.kernel.execution.models import (
    ErrorCategory,
    StepError,
)
from perdura.kernel.execution.step_interruption import (
    EFFECT_UNCERTAINTY_CLAUSE,
    InterruptedInboxDisposition,
    StepInterruptionEvidence,
    derive_step_execution_evidence,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.run.commands import RecoverInterruptedStep
from perdura.kernel.run.definitions import RECOVER_INTERRUPTED_STEP
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_CANCELLED,
    RECORD_SYSCALL_OUTCOME_UNKNOWN,
    RecordSyscallCancelled,
    RecordSyscallOutcomeUnknown,
)
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.primitive.identities import (
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)

RUNTIME_INTERRUPTED_BEFORE_EXECUTION = SyscallErrorCode(
    "runtime_interrupted_before_execution"
)
RUNTIME_INTERRUPTED_DURING_EXECUTION = SyscallErrorCode(
    "runtime_interrupted_during_execution"
)


@dataclass(frozen=True)
class InterruptedOperationDecision:
    """What one restart decides about one operation a lost runtime left behind.

    ``outcome_is_unknown`` belongs beside the Command rather than being
    re-derived from it, because the Step's ``StepExecutionEvidence`` and the
    operation's own settlement must state the same thing. One decision
    produces both.
    """

    command: Command | None
    outcome_is_unknown: bool


_NOTHING_TO_SETTLE = InterruptedOperationDecision(
    command=None, outcome_is_unknown=False
)


@runtime_checkable
class InterruptedOperationRecovery(Protocol):
    """The one rule a run applies to an operation its lost runtime left unsettled.

    One implementation records the truthful outcome. A started operation
    settles as outcome-unknown; one that never began records that it did not
    start. The run does not select a second command in order to hide that
    outcome.
    """

    def __call__(
        self,
        operation: OperationRecord,
        *,
        occurred_at: OccurredAt,
    ) -> InterruptedOperationDecision: ...


def _operation_call_label(operation: OperationRecord) -> str:
    """The call as the Agent reads it: tool and recorded, masked arguments."""

    request = operation.request
    tool = request.tool_name or str(request.name)
    return call_label(tool, request.arguments) or tool


def _not_started_command(
    operation: OperationRecord,
    *,
    occurred_at: OccurredAt,
    cause: str | None = None,
) -> Command:
    """Record one operation as never dispatched, with the cause if one is known."""

    command_id = derive_syscall_command_id(
        operation.operation_id,
        "runtime-interrupted-cancelled",
    )
    return Command(
        command_id=command_id,
        name=RECORD_SYSCALL_CANCELLED,
        data=RecordSyscallCancelled(
            operation_id=operation.operation_id,
            message_id=derive_message_id(command_id, 0),
            occurred_at=occurred_at,
            error=SyscallError(
                category=SyscallErrorCategory.INTERNAL,
                code=RUNTIME_INTERRUPTED_BEFORE_EXECUTION,
                developer=DeveloperDiagnostic(
                    summary="operation did not start, so it had no effect"
                    + ("" if cause is None else f": {cause}")
                ),
                agent_sentence=call_outcome_sentence(
                    _operation_call_label(operation), CallOutcome.NOT_STARTED, cause
                ),
                details={"operation_id": str(operation.operation_id)},
            ),
        ),
    )


def settle_interrupted_operation(
    operation: OperationRecord,
    *,
    occurred_at: OccurredAt,
) -> InterruptedOperationDecision:
    """Carry an interrupted operation's unknown status forward.

    The complete runtime's decision, and the one every existing behaviour
    test describes. An operation the lost runtime had dispatched but never
    settled may have left its effect behind, so it settles as
    ``OUTCOME_UNKNOWN`` and the Step's evidence names it: the Task that
    resumes is told the effect's status is unresolved rather than told it
    never happened.
    """

    if operation.phase is OperationPhase.REQUEST_COMMITTED:
        # A person may already have granted this call. Cancelling it as
        # "never started" would drop that decision. Dead sources are cancelled
        # by recovery; a live goal resumes the same operation once.
        if operation.authorization is not None:
            return _NOTHING_TO_SETTLE
        return InterruptedOperationDecision(
            command=_not_started_command(operation, occurred_at=occurred_at),
            outcome_is_unknown=False,
        )
    if operation.phase is not OperationPhase.EXECUTING:
        return _NOTHING_TO_SETTLE
    command_id = derive_syscall_command_id(
        operation.operation_id,
        "runtime-interrupted-outcome-unknown",
    )
    return InterruptedOperationDecision(
        command=Command(
            command_id=command_id,
            name=RECORD_SYSCALL_OUTCOME_UNKNOWN,
            data=RecordSyscallOutcomeUnknown(
                operation_id=operation.operation_id,
                message_id=derive_message_id(command_id, 0),
                occurred_at=occurred_at,
                error=SyscallError(
                    category=SyscallErrorCategory.INTERNAL,
                    code=RUNTIME_INTERRUPTED_DURING_EXECUTION,
                    developer=DeveloperDiagnostic(
                        summary=(
                            "operation started and its result was not recorded; "
                            "whether it took effect is unknown"
                        )
                    ),
                    agent_sentence=call_outcome_sentence(
                        _operation_call_label(operation), CallOutcome.OUTCOME_UNKNOWN
                    ),
                    details={"operation_id": str(operation.operation_id)},
                ),
            ),
        ),
        outcome_is_unknown=True,
    )


def cancel_unstarted_call(
    operation: OperationRecord, *, cause: str, occurred_at: OccurredAt
) -> Command:
    """End a call that was never dispatched and that nothing can dispatch now."""

    return _not_started_command(operation, occurred_at=occurred_at, cause=cause)


def cancel_unstarted_operations(
    state: ContextState, run_id: RunId, *, occurred_at: OccurredAt
) -> tuple[Command, ...]:
    """Record the calls a Run never began, one that awaits an approval included.

    No Step of the Run comes back to start them.
    """

    return tuple(
        _not_started_command(operation, occurred_at=occurred_at)
        for operation in state.unsettled_operations()
        if operation.run_id == run_id
        and operation.phase is OperationPhase.REQUEST_COMMITTED
    )


def plan_interrupted_step_recovery(
    state: ContextState,
    *,
    recovered_by: RuntimeComponentId,
    occurred_at: OccurredAt,
    operation_recovery: InterruptedOperationRecovery = settle_interrupted_operation,
    steps_ended: bool = False,
) -> tuple[Command, ...]:
    """Settle every active interrupted Step without re-executing Agent code.

    A Step whose code never began executing settles the same way a Step that
    ran does -- every interrupted Step settles -- but is retried: its
    reserved inbox goes back to pending (``InterruptedInboxDisposition
    .REQUEUED``) rather than being retained as a prior turn, so a fresh Step
    re-admits the same work. A Step whose code began executing settles as
    failed and states what is durably known about how far it got.

    "Code began" is evidenced by a fact about execution, not by the presence
    of a decision: the ``model.infer`` operation is written at request time,
    before the LLM call returns, so a Step can hold one without a line of its
    code ever running. The sandbox subprocess enforces
    ``FIRST_SANDBOX_OPERATION_ORDINAL`` as the first operation identity it can
    ever mint (``SandboxProcessContext.begin_step_identity``), and that call
    is unreachable before ``exec_step`` actually runs the Step's canonical
    code. So any operation recorded under this Step other than its decision is
    proof the sandbox began running it; no other durable signal (in-process
    line trackers, tool call buffers) survives a runtime restart to serve as
    one.

    ``steps_ended`` states that this Host runs no Steps. No later Step then
    takes the work up, so the Run ends whatever the Step had reached, and the
    inference of its replacement answers the same input.
    """

    commands: list[Command] = []
    steps = tuple(
        sorted(
            (step for step in state.steps if _is_active_interrupted_step(state, step)),
            key=lambda step: (str(step.run_id), int(step.seq), str(step.step_id)),
        )
    )
    for step in steps:
        operations = state.operations.submitted_by_step(step.step_id)
        step_decision = state.operations.decision_of(step.step_id)
        decision_operation_id = (
            None if step_decision is None else step_decision.operation_id
        )
        code_operation_ids = tuple(
            operation.operation_id
            for operation in operations
            if operation.operation_id != decision_operation_id
        )
        unknown_ids: list[OperationId] = []
        for operation in operations:
            decision = operation_recovery(operation, occurred_at=occurred_at)
            if decision.command is not None:
                commands.append(decision.command)
            if _is_runtime_interruption_unknown(operation):
                unknown_ids.append(operation.operation_id)
                continue
            if decision.outcome_is_unknown:
                unknown_ids.append(operation.operation_id)
        execution = derive_step_execution_evidence(
            operations,
            decision=step_decision,
            outcome_unknown_operation_ids=unknown_ids,
        )
        disposition = _inbox_disposition(
            state,
            step,
            decision=step_decision,
            code_began=execution.code_began,
        )
        evidence = StepInterruptionEvidence(
            recovered_by=recovered_by,
            execution=execution,
            inbox_disposition=disposition,
        )
        interruption_summary = _step_interruption_summary(
            code_began=execution.code_began,
            code_operation_count=len(code_operation_ids),
            steps_ended=steps_ended,
        )
        command_id = derive_step_exit_command_id(step.started_message_id)
        commands.append(
            Command(
                command_id=command_id,
                name=RECOVER_INTERRUPTED_STEP,
                data=RecoverInterruptedStep(
                    context_id=step.context_id,
                    run_id=step.run_id,
                    step_id=step.step_id,
                    attempt=step.attempt,
                    error=StepError(
                        category=ErrorCategory.EXECUTION_FAILED,
                        developer=DeveloperDiagnostic(summary=interruption_summary),
                        agent_sentence=stated_text_sentence(
                            None,
                            interruption_summary,
                            FailureClause.DID_NOT_COMPLETE,
                            subject="This Step",
                        ),
                        location="run.interrupted_step_recovery",
                    ),
                    interruption=evidence,
                    steps_ended=steps_ended,
                    message_id=derive_step_terminal_message_id(step.started_message_id),
                    occurred_at=occurred_at,
                    source=RuntimeMessageSource(
                        kind=MessageSourceKind.RUNTIME,
                        content_authority=MessageAuthority.RUNTIME,
                        component_id=recovered_by,
                    ),
                ),
            )
        )
    return tuple(commands)


def _step_interruption_summary(
    *, code_began: bool, code_operation_count: int, steps_ended: bool
) -> str:
    if not code_began and steps_ended:
        return "This Step's code did not start"
    if not code_began:
        return (
            "This Step's code did not start; the same work runs again as a fresh Step"
        )
    return (
        f"This Step stopped after {code_operation_count} recorded operation(s); "
        f"{EFFECT_UNCERTAINTY_CLAUSE}"
    )


def _is_active_interrupted_step(
    state: ContextState,
    step: StepProjection,
) -> bool:
    if step.terminal is not None:
        return False
    task = state.run(step.run_id)
    return (
        task.phase in {RunPhase.RUNNING, RunPhase.PAUSING, RunPhase.CANCELLING}
        and task.attempt == step.attempt
    )


def _is_runtime_interruption_unknown(operation: OperationRecord) -> bool:
    return (
        operation.outcome is OperationOutcome.OUTCOME_UNKNOWN
        and operation.error is not None
        and operation.error.code == RUNTIME_INTERRUPTED_DURING_EXECUTION
    )


def _inbox_disposition(
    state: ContextState,
    step: StepProjection,
    *,
    decision: OperationRecord | None,
    code_began: bool,
) -> InterruptedInboxDisposition:
    """Decide whether the Step's reserved inbox is retried or kept as history.

    Driven by ``code_began``, not by whether a decision was recorded: a
    completed-but-unacted-on inference is not a reason to keep the Step.
    Its inbox goes
    back to pending exactly like a Step that recorded no decision at all, so
    the next Step re-admits the same work as if this one never happened.
    The recorded prompt's visible mailbox IDs are the Agent-visible inbox;
    Step ``inbox_message_ids`` is reserved Step input and may name a prior
    ``step.report``. Those two tuples are not compared.
    """

    if not code_began:
        return InterruptedInboxDisposition.REQUEUED
    if decision is None:
        raise ValueError(
            "interrupted_step_recovery._inbox_disposition: code began with no "
            f"recorded decision; step_id={step.step_id!r}"
        )
    if state.step_prompts.get(step.step_id) is None:
        raise ValueError(
            "interrupted_step_recovery._inbox_disposition: code began with no "
            f"recorded prompt; step_id={step.step_id!r}"
        )
    return InterruptedInboxDisposition.RETAINED_IN_PRIOR_TURN


__all__ = [
    "RUNTIME_INTERRUPTED_BEFORE_EXECUTION",
    "RUNTIME_INTERRUPTED_DURING_EXECUTION",
    "InterruptedOperationDecision",
    "InterruptedOperationRecovery",
    "cancel_unstarted_call",
    "cancel_unstarted_operations",
    "plan_interrupted_step_recovery",
    "settle_interrupted_operation",
]
