"""End what retired Runs left open, once, when a Context's execution starts.

A Run that was queued, running, pausing or cancelling when its last Host
stopped is ended with the commands that ended it before, its interrupted Step
is settled without running its code again, and the calls it never began are
recorded as not started. Each pass plans from committed state, so a stop in
the middle leaves the rest to the next start.
"""

from __future__ import annotations

from perdura.abi.context import ContextControlAction
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    CancellationMode,
    CancellationModeOrigin,
    ErrorCategory,
)
from perdura.kernel.execution.step_interruption import (
    derive_step_execution_evidence,
)
from perdura.kernel.legacy.runs import open_runs, run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.run.commands import CancelRun, FailRun, PauseRun
from perdura.kernel.run.definitions import CANCEL_RUN, FAIL_RUN, PAUSE_RUN
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.interrupted_step_recovery import (
    cancel_unstarted_operations,
    plan_interrupted_step_recovery,
)
from perdura.kernel.run.models import MUTATING_RUN_PHASES, RunRecord
from perdura.kernel.syscall.interrupted_operation_recovery import (
    InterruptedOperationRecovery,
    settle_interrupted_operation,
)
from perdura.primitive.identities import MessageId, OccurredAt, RuntimeComponentId

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("context-execution"),
)
_STOPPED = "Execution stopped before it finished"
_MAINTENANCE_STOPPED = (
    "The Host stopped during this Maintenance; its edits were discarded"
)


def needs_closure(state: ContextState) -> bool:
    """Whether a retired Run or its Step is still open in this state."""

    return bool(open_runs(state)) or state.has_active_step()


def legacy_closure(
    state: ContextState,
    *,
    occurred_at: OccurredAt,
    operation_recovery: InterruptedOperationRecovery = settle_interrupted_operation,
) -> tuple[Command, ...]:
    """The next commands that end what retired Runs left open, none when ended.

    `state` holds the Context's history. The caller commits the commands,
    reads the state again and asks once more, until nothing is left.
    """

    if not needs_closure(state):
        return ()
    controlled = _controlled(state)
    if controlled:
        return controlled
    for run in state.runs:
        if run.phase in MUTATING_RUN_PHASES:
            unstarted = cancel_unstarted_operations(
                state, run.invocation.run_id, occurred_at=occurred_at
            )
            if unstarted:
                return unstarted
    try:
        recovery = plan_interrupted_step_recovery(
            state,
            recovered_by=_SOURCE.component_id,
            occurred_at=occurred_at,
            operation_recovery=operation_recovery,
            steps_ended=True,
        )
    except Exception:
        # A Step whose recovery cannot be planned ends with its Run.
        return tuple(
            _fail(run, _STOPPED, occurred_at=occurred_at)
            for run in state.runs
            if run.phase is RunPhase.RUNNING
        )
    if recovery:
        return recovery
    return tuple(
        command
        for run in state.runs
        if (command := _end(state, run, occurred_at=occurred_at)) is not None
    )


def _controlled(state: ContextState) -> tuple[Command, ...]:
    """Pause or cancel the retired Run an operator asked to, if still due."""

    record = state.record
    if (
        record.control_execution_id is None
        or record.control_message_id is None
        or record.control_occurred_at is None
        or record.control_action
        not in {ContextControlAction.PAUSE, ContextControlAction.CANCEL}
    ):
        return ()
    try:
        run = run_by_id(state, record.control_execution_id)
    except ValueError:
        return ()
    if run.phase not in {RunPhase.QUEUED, RunPhase.RUNNING}:
        return ()
    pause = record.control_action is ContextControlAction.PAUSE
    name = PAUSE_RUN if pause else CANCEL_RUN
    command_id = derive_downstream_command_id(record.control_message_id, name)
    data = (PauseRun if pause else CancelRun)(
        context_id=state.record.context_id,
        run_id=run.invocation.run_id,
        message_id=derive_message_id(command_id, 0),
        occurred_at=record.control_occurred_at,
        source=_SOURCE,
    )
    return (Command(command_id=command_id, name=name, data=data),)


def _end(
    state: ContextState, run: RunRecord, *, occurred_at: OccurredAt
) -> Command | None:
    """The command that ends one retired Run, None when it has ended."""

    if run.phase is RunPhase.RUNNING:
        return _fail(run, _STOPPED, occurred_at=occurred_at)
    if run.phase is RunPhase.PAUSING:
        command_id = derive_downstream_command_id(_anchor(run), PAUSE_RUN)
        return Command(
            command_id=command_id,
            name=PAUSE_RUN,
            data=PauseRun(
                context_id=run.invocation.context_id,
                run_id=run.invocation.run_id,
                message_id=derive_message_id(command_id, 0),
                occurred_at=occurred_at,
                source=_SOURCE,
            ),
        )
    if run.phase is RunPhase.CANCELLING:
        if run.cancellation_reason is None:
            raise ValueError("A cancelling Run requires its actual reason")
        command_id = derive_downstream_command_id(_anchor(run), CANCEL_RUN)
        return Command(
            command_id=command_id,
            name=CANCEL_RUN,
            data=CancelRun(
                context_id=run.invocation.context_id,
                run_id=run.invocation.run_id,
                reason=run.cancellation_reason,
                mode=CancellationMode.HARD,
                mode_origin=CancellationModeOrigin.ESCALATED,
                message_id=derive_message_id(command_id, 0),
                occurred_at=occurred_at,
                source=_SOURCE,
            ),
        )
    if (
        run.phase is RunPhase.QUEUED
        and state.code_runs.admission_for_legacy_run(run.invocation.run_id) is None
    ):
        if state.context_sections.staged_edits_of(run.invocation.run_id):
            return _fail(
                run,
                _MAINTENANCE_STOPPED,
                occurred_at=occurred_at,
                category=ErrorCategory.EXECUTION_FAILED,
            )
        return _fail(run, _STOPPED, occurred_at=occurred_at)
    return None


def _fail(
    run: RunRecord,
    cause: str,
    *,
    occurred_at: OccurredAt,
    category: ErrorCategory = ErrorCategory.SANDBOX_FAILED,
) -> Command:
    command_id = derive_downstream_command_id(_anchor(run), FAIL_RUN)
    return Command(
        command_id=command_id,
        name=FAIL_RUN,
        data=FailRun(
            context_id=run.invocation.context_id,
            run_id=run.invocation.run_id,
            error=RunFailure(
                category=category,
                developer=DeveloperDiagnostic(summary=cause),
                agent_sentence=stated_text_sentence(
                    None, cause, FailureClause.DID_NOT_COMPLETE, subject="This Agent"
                ),
                exit_code=1,
            ),
            origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
            execution_evidence=derive_step_execution_evidence(
                (), decision=None, outcome_unknown_operation_ids=()
            ),
            message_id=derive_message_id(command_id, 0),
            occurred_at=occurred_at,
            source=_SOURCE,
        ),
    )


def _anchor(run: RunRecord) -> MessageId:
    anchor = run.transition_message_id or run.admitted_message_id
    if anchor is None:
        raise ValueError("A retired Run requires its admission or transition")
    return anchor


__all__ = ["legacy_closure", "needs_closure"]
