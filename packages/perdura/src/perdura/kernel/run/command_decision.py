"""Typed Run command dispatch and its canonical refusal boundary."""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.notice.message import (
    Message,
    require_closed_frozen_model_instance,
)
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    CancellationMode,
    CancellationModeOrigin,
    CancellationReason,
    ErrorCategory,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_interruption import (
    StepFailureOrigin,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.authorization import authorization_wait_resumable
from perdura.kernel.run.commands import (
    CancelRun,
    FailRun,
    PauseRun,
    RecordStepExit,
    RecoverInterruptedStep,
    RunCommand,
    RunContinue,
    RunFail,
    StartRun,
    StartStep,
)
from perdura.kernel.run.decision_support import PreparedRunDecision, RunDecisionServices
from perdura.kernel.run.failure import RunFailure, RunFailureClaimOrigin
from perdura.kernel.run.inbox_lane import (
    PendingLaneClassifier,
)
from perdura.kernel.run.lifecycle_decisions import (
    decide_cancel_run,
    decide_fail_run,
    decide_pause_run,
    decide_start_run,
)
from perdura.kernel.run.step_decisions import (
    decide_record_step_exit,
    decide_start_step,
    step_exit_messages,
)
from pydantic import BaseModel

type RunDecision = PreparedRunDecision | tuple[Message, ...]
type RunCommandHandler = Callable[
    [RunCommand, ContextState, RunDecisionServices], RunDecision
]


def _for_command[CommandT: RunCommand](
    command_type: type[CommandT],
    handler: Callable[[CommandT, ContextState, RunDecisionServices], RunDecision],
) -> RunCommandHandler:
    def invoke(
        data: RunCommand, context: ContextState, services: RunDecisionServices
    ) -> RunDecision:
        if not isinstance(data, command_type):
            raise TypeError("Execution handler requires its registered Run command")
        return handler(data, context, services)

    return invoke


def _recover_interrupted_step(
    data: RecoverInterruptedStep, context: ContextState, services: RunDecisionServices
) -> tuple[Message, ...]:
    execution_config = services.execution_config
    pending_lane = services.pending_lane
    message_definitions = services.message_definitions
    step = context.step(data.step_id)
    if step.terminal is not None:
        raise ValueError("Interrupted Step is already settled")
    run = context.run(data.run_id)
    operations = context.operations.submitted_by_step(data.step_id)
    # An effect that may have started still fails the Run. A call that only
    # waited for authorization has no effect to protect, so the same Run stays
    # live and a later Step finishes that operation. The lost Step is not replayed.
    unknown_effect = bool(
        data.interruption.execution.outcome_unknown_operation_ids
    ) or any(
        operation.phase is OperationPhase.EXECUTING
        or operation.outcome is OperationOutcome.OUTCOME_UNKNOWN
        for operation in operations
    )
    # Shutdown may have admitted a later Step before its code began. The
    # original pre-effect wait still belongs to this Run, not to that Step.
    continue_authorization = not (unknown_effect or data.steps_ended) and any(
        authorization_wait_resumable(context, operation)
        for operation in context.operations.of_run(data.run_id)
    )
    terminal = (
        StepTerminal(
            kind=StepTerminalKind.CANCELLED,
            output=None,
            error=None,
            cancellation_reason=run.cancellation_reason
            or CancellationReason.USER_REQUESTED,
            cancellation_mode=run.cancellation_mode or CancellationMode.GRACEFUL,
            cancellation_mode_origin=run.cancellation_mode_origin
            or CancellationModeOrigin.REQUESTED,
            execution=data.interruption.execution,
        )
        if context.record.lifecycle is not ContextLifecycle.OPEN
        or run.phase is RunPhase.CANCELLING
        else StepTerminal(
            kind=StepTerminalKind.FAILED,
            output=None,
            error=data.error,
            failure_origin=StepFailureOrigin.RUNTIME_INTERRUPTED,
            interruption=data.interruption,
        )
    )
    recovered = RecordStepExit(
        context_id=data.context_id,
        run_id=data.run_id,
        step_id=data.step_id,
        attempt=data.attempt,
        message_id=data.message_id,
        occurred_at=data.occurred_at,
        source=data.source,
        terminal=terminal,
        # A Step whose code never began did nothing; its Run continues and a
        # fresh Step re-admits the same work. Only lost code fails the Run.
        # Without Steps the Run ends here, and a pausing one is paused next.
        transition=(
            RunContinue()
            if terminal.kind is StepTerminalKind.CANCELLED
            or (terminal.interrupted_before_code and not data.steps_ended)
            or (data.steps_ended and run.phase is RunPhase.PAUSING)
            or continue_authorization
            else RunFail(
                error=RunFailure(
                    category=ErrorCategory.SANDBOX_FAILED,
                    developer=data.error.developer,
                    agent_sentence=data.error.agent_sentence,
                    exit_code=1,
                ),
                origin=RunFailureClaimOrigin.SYSTEM_TERMINAL,
            )
        ),
    )
    return decide_run_command(
        recovered,
        context,
        execution_config=execution_config,
        pending_lane=pending_lane,
        message_definitions=message_definitions,
    )


_COMMAND_HANDLERS: dict[type[RunCommand], RunCommandHandler] = {
    CancelRun: _for_command(CancelRun, decide_cancel_run),
    FailRun: _for_command(FailRun, decide_fail_run),
    RecoverInterruptedStep: _for_command(
        RecoverInterruptedStep, _recover_interrupted_step
    ),
    PauseRun: _for_command(PauseRun, decide_pause_run),
    StartRun: _for_command(StartRun, decide_start_run),
    StartStep: _for_command(StartStep, decide_start_step),
    RecordStepExit: _for_command(RecordStepExit, decide_record_step_exit),
}


def decide_run_command(
    data: BaseModel,
    state: BaseModel,
    resolved: BaseModel | None = None,
    *,
    execution_config: StepExecutionConfig,
    pending_lane: PendingLaneClassifier,
    message_definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[Message, ...]:
    del resolved
    if not isinstance(data, RunCommand):
        raise TypeError("Execution command requires a Run command")
    context = require_closed_frozen_model_instance(
        state, model_type=ContextState, location="run.command.state"
    )
    context.run(data.run_id)
    services = RunDecisionServices(execution_config, pending_lane, message_definitions)
    try:
        for command_type, handler in _COMMAND_HANDLERS.items():
            if isinstance(data, command_type):
                decision = handler(data, context, services)
                break
        else:
            raise TypeError("Unknown execution command")
    except ValueError as error:
        raise ContextCommandRefused(str(error)) from error
    if isinstance(decision, PreparedRunDecision):
        command = decision.data
        if isinstance(command, RecordStepExit):
            return step_exit_messages(
                command,
                context,
                decision.message,
                decision.reduced,
                decision.no_progress_since,
                services,
            )
        return (decision.message, *decision.trailing_messages)
    return decision
