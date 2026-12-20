"""Canonical Run lifecycle command handlers."""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationPhase
from perdura.abi.notice.message import (
    Message,
    MessageMeta,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.execution_identity import derive_step_terminal_message_id
from perdura.kernel.execution.models import (
    CancellationMode,
    CancellationReason,
    StepError,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.opening_brief import (
    run_opening_brief_messages,
)
from perdura.kernel.execution.step_interruption import (
    derive_step_execution_evidence,
)
from perdura.kernel.run.commands import (
    CancelRun,
    FailRun,
    PauseRun,
    RunContinue,
    RunFail,
    StartRun,
)
from perdura.kernel.run.decision_support import (
    PreparedRunDecision,
    RunDecisionServices,
    prepare_run_message,
)
from perdura.kernel.run.messages import (
    RUN_CANCEL_REQUESTED,
    RUN_FAILED,
    RUN_PAUSE_REQUESTED,
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    RunChanged,
    RunStarted,
    StepExitRecorded,
)
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.kernel.run.reducer import project_step_exit_phase, reduce_run_message


def decide_pause_run(
    data: PauseRun, context: ContextState, services: RunDecisionServices
) -> PreparedRunDecision:
    del services
    run = context.run(data.run_id)
    if context.record.lifecycle is not ContextLifecycle.OPEN:
        raise ValueError("Only an execution in an open Context can be paused")
    active = context.active_step(data.run_id)
    if run.phase not in {RunPhase.QUEUED, RunPhase.RUNNING} and not (
        run.phase is RunPhase.PAUSING and active is None
    ):
        raise ValueError("Only current unfinished execution can be paused")
    updated = run.model_copy(
        update={
            "phase": RunPhase.PAUSING if active is not None else RunPhase.PAUSED,
            "pause_requested": active is not None,
            "transition_message_id": data.message_id,
            "transitioned_at": data.occurred_at,
        }
    )
    name = RUN_PAUSE_REQUESTED
    payload = RunChanged(run=updated)
    return prepare_run_message(data, context, name, payload)


def decide_start_run(
    data: StartRun, context: ContextState, services: RunDecisionServices
) -> PreparedRunDecision:
    del services
    return prepare_run_message(
        data,
        context,
        RUN_STARTED,
        RunStarted(run_id=data.run_id),
        trailing_messages=run_opening_brief_messages(data, context),
    )


def decide_cancel_run(
    command: CancelRun, context: ContextState, services: RunDecisionServices
) -> tuple[Message, ...]:
    del services
    run = context.run(command.run_id)
    if run.phase in SETTLED_RUN_PHASES:
        raise ValueError(
            "Run is already settled; retry the committed cancellation Command"
        )
    active = context.active_step(command.run_id)
    messages: tuple[Message, ...] = ()
    if active is not None and command.mode is CancellationMode.HARD:
        submitted = context.operations.submitted_by_step(active.step_id)
        evidence = derive_step_execution_evidence(
            submitted,
            decision=context.operations.decision_of(active.step_id),
            outcome_unknown_operation_ids=(
                operation.operation_id
                for operation in submitted
                if operation.phase is not OperationPhase.SETTLED
            ),
        )
        terminal = StepTerminal(
            kind=StepTerminalKind.CANCELLED,
            output=None,
            error=None,
            cancellation_reason=command.reason,
            cancellation_mode=command.mode,
            cancellation_mode_origin=command.mode_origin,
            execution=evidence,
        )
        ended = Message(
            meta=MessageMeta(
                id=derive_step_terminal_message_id(active.started_message_id),
                name=STEP_EXIT_RECORDED,
                at=command.occurred_at,
                source=command.source,
            ),
            data=StepExitRecorded(
                context_id=command.context_id,
                run_id=command.run_id,
                step_id=active.step_id,
                attempt=active.attempt,
                terminal=terminal,
                execution=None,
                transition=RunContinue(),
                phase=project_step_exit_phase(
                    run, active.mode, terminal, RunContinue()
                ),
            ),
        )
        reduced = reduce_run_message(context, ended)
        if not isinstance(reduced, ContextState):
            raise TypeError("Cancellation must preserve Context ownership")
        context, run, messages = reduced, reduced.run(command.run_id), (ended,)
    phase = (
        RunPhase.CANCELLED
        if active is None or command.mode is CancellationMode.HARD
        else RunPhase.CANCELLING
    )
    updated = run.model_copy(
        update={
            "phase": phase,
            "cancellation_reason": command.reason,
            "cancellation_mode": command.mode,
            "cancellation_mode_origin": command.mode_origin,
            "transition_message_id": command.message_id,
            "transitioned_at": command.occurred_at,
            "settled_at": command.occurred_at if phase is RunPhase.CANCELLED else None,
            "pause_requested": False,
        }
    )
    cancelled = Message(
        meta=MessageMeta(
            id=command.message_id,
            name=RUN_CANCEL_REQUESTED,
            at=command.occurred_at,
            source=command.source,
        ),
        data=RunChanged(run=updated),
    )
    reduce_run_message(context, cancelled)
    return (*messages, cancelled)


def decide_fail_run(
    command: FailRun, context: ContextState, services: RunDecisionServices
) -> tuple[Message, ...]:
    del services
    run = context.run(command.run_id)
    if run.phase in SETTLED_RUN_PHASES:
        raise ValueError("Run is already settled")
    active = context.active_step(command.run_id)
    if command.open_step_id is not None and (
        active is None or active.step_id != command.open_step_id
    ):
        raise ValueError("Failure names a Step that is no longer open")
    messages: tuple[Message, ...] = ()
    if active is not None:
        cancelling = run.phase is RunPhase.CANCELLING
        terminal = (
            StepTerminal(
                kind=StepTerminalKind.CANCELLED,
                output=None,
                error=None,
                cancellation_reason=run.cancellation_reason
                or CancellationReason.POLICY,
                cancellation_mode=run.cancellation_mode or CancellationMode.HARD,
                execution=command.execution_evidence,
            )
            if cancelling
            else StepTerminal(
                kind=StepTerminalKind.ERROR,
                output=None,
                error=StepError(
                    category=command.error.category,
                    developer=command.error.developer,
                    agent_sentence=command.error.agent_sentence,
                    location="run.fail",
                ),
                execution=command.execution_evidence,
            )
        )
        ended = Message(
            meta=MessageMeta(
                id=derive_step_terminal_message_id(active.started_message_id),
                name=STEP_EXIT_RECORDED,
                at=command.occurred_at,
                source=command.source,
            ),
            data=StepExitRecorded(
                context_id=command.context_id,
                run_id=command.run_id,
                step_id=active.step_id,
                attempt=active.attempt,
                terminal=terminal,
                execution=None,
                transition=RunFail(error=command.error, origin=command.origin),
                phase=project_step_exit_phase(
                    run,
                    active.mode,
                    terminal,
                    RunFail(error=command.error, origin=command.origin),
                ),
            ),
        )
        reduced = reduce_run_message(context, ended)
        if not isinstance(reduced, ContextState):
            raise TypeError("Run reducer must preserve Context ownership")
        context = reduced
        run = context.run(command.run_id)
        messages = (ended,)
    phase = (
        RunPhase.CANCELLED
        if run.phase in {RunPhase.CANCELLING, RunPhase.CANCELLED}
        else RunPhase.FAILED
    )
    updated = run.model_copy(
        update={
            "phase": phase,
            "settled_at": command.occurred_at,
            "error": command.error if phase is RunPhase.FAILED else None,
            "failure_claim_origin": command.origin
            if phase is RunPhase.FAILED
            else None,
            "pause_requested": False,
            "transition_message_id": command.message_id,
            "transitioned_at": command.occurred_at,
        }
    )
    failed = Message(
        meta=MessageMeta(
            id=command.message_id,
            name=RUN_FAILED,
            at=command.occurred_at,
            source=command.source,
        ),
        data=RunChanged(run=updated),
    )
    reduce_run_message(context, failed)
    return (*messages, failed)
