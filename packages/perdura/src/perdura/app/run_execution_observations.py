"""One reading of canonical Run and Step facts for lifecycle consumers."""

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason
from perdura.contracts.execution_events import (
    RunEventKind,
    RunExecutionEvent,
    RunStepTextOutput,
)
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.kernel.context.messages import RunAdmitted
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import CancellationReason
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.run.commands import RunFail, RunWait
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.messages import (
    RUN_IDLE,
    STEP_EXIT_RECORDED,
    STEP_STARTED,
    RunChanged,
    RunIdle,
    RunStarted,
    StepExitRecorded,
    StepStarted,
)
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import RunId

_STEP_TEXT_OUTPUT_PHASES = frozenset(
    {
        RunPhase.WAITING,
        RunPhase.SUCCEEDED,
        RunPhase.FAILED,
        RunPhase.CANCELLED,
    }
)


def observed_step_text_output(step: StepProjection | None) -> RunStepTextOutput | None:
    if step is None or step.execution is None:
        return None
    output = step.execution.text_output
    if not output.display:
        return None
    return RunStepTextOutput(
        text=output.display,
        total_characters=output.total_characters,
        omitted_characters=output.omitted_characters,
    )


def _phase_reason(
    phase: RunPhase,
    *,
    wait_reason: RunWaitReason | None = None,
    failure: RunFailure | None = None,
    cancellation_reason: CancellationReason | None = None,
) -> str | None:
    if phase is RunPhase.WAITING:
        return None if wait_reason is None else wait_reason.kind.value
    if phase is RunPhase.PAUSING:
        return "Pause requested; the current Step is settling."
    if phase is RunPhase.PAUSED:
        return "Run paused at a Step boundary."
    if phase is RunPhase.FAILED:
        return None if failure is None else failure.developer.summary
    if phase in {RunPhase.CANCELLING, RunPhase.CANCELLED}:
        return None if cancellation_reason is None else cancellation_reason.value
    return None


def observe_run_execution_message(
    positioned: PositionedMessage, *, state: ContextState, run_id: RunId
) -> tuple[RunExecutionEvent, ...]:
    position, _, message = positioned
    context_id = state.record.context_id
    cursor = encode_message_log_cursor(position, context_id=context_id, run_id=run_id)
    payload = message.data
    if message.meta.name == RUN_IDLE and isinstance(payload, RunIdle):
        if (payload.context_id, payload.run_id) != (context_id, run_id):
            return ()
        return (
            RunExecutionEvent(
                kind=RunEventKind.IDLE,
                context_id=context_id,
                run_id=run_id,
                source_message_id=message.meta.id,
                step_id=payload.step_id,
                idle_reason=payload.reason,
                cursor=cursor,
            ),
        )
    if message.meta.name == STEP_STARTED and isinstance(payload, StepStarted):
        step = payload.step
        if (step.context_id, step.run_id) != (context_id, run_id):
            return ()
        return (
            RunExecutionEvent(
                kind=RunEventKind.STEP_STARTED,
                context_id=context_id,
                run_id=run_id,
                source_message_id=message.meta.id,
                step_id=step.step_id,
                step_seq=step.seq,
                inbox_message_ids=step.inbox_message_ids,
                cursor=cursor,
            ),
        )
    if message.meta.name == STEP_EXIT_RECORDED and isinstance(
        payload, StepExitRecorded
    ):
        if (payload.context_id, payload.run_id) != (context_id, run_id):
            return ()
        step = state.step(payload.step_id)
        phase = payload.phase
        wait_reason = (
            payload.transition.reason
            if phase is RunPhase.WAITING and isinstance(payload.transition, RunWait)
            else None
        )
        events = (
            RunExecutionEvent(
                kind=RunEventKind.STEP_SETTLED,
                context_id=context_id,
                run_id=run_id,
                source_message_id=message.meta.id,
                step_id=payload.step_id,
                step_seq=step.seq,
                inbox_message_ids=step.inbox_message_ids,
                cursor=cursor,
            ),
            RunExecutionEvent(
                kind=RunEventKind.PHASE_CHANGED,
                context_id=context_id,
                run_id=run_id,
                source_message_id=message.meta.id,
                step_id=payload.step_id,
                phase=phase,
                reason=_phase_reason(
                    phase,
                    wait_reason=wait_reason,
                    failure=payload.transition.error
                    if isinstance(payload.transition, RunFail)
                    else None,
                    cancellation_reason=payload.terminal.cancellation_reason,
                ),
                wait_reason=wait_reason,
                step_text_output=observed_step_text_output(step)
                if phase in _STEP_TEXT_OUTPUT_PHASES
                else None,
                cursor=cursor,
            ),
        )
        return events
    if isinstance(payload, RunStarted):
        identity = state.record.context_id, payload.run_id
        phase = RunPhase.RUNNING
        wait_reason = None
        failure = None
        cancellation_reason = None
    elif isinstance(payload, (RunChanged, RunAdmitted)):
        run = payload.run
        identity = run.invocation.context_id, run.invocation.run_id
        phase = run.phase
        wait_reason = run.wait_reason
        failure = run.error
        cancellation_reason = run.cancellation_reason
    else:
        return ()
    if identity != (context_id, run_id):
        return ()
    step = next(
        (
            step
            for step in state.steps
            if message.meta.caused_by is not None
            and step.run_id == run_id
            and (
                step.terminal_message_id == message.meta.caused_by
                or step.started_message_id == message.meta.caused_by
            )
        ),
        None,
    )
    return (
        RunExecutionEvent(
            kind=RunEventKind.PHASE_CHANGED,
            context_id=context_id,
            run_id=run_id,
            source_message_id=message.meta.id,
            phase=phase,
            reason=_phase_reason(
                phase,
                wait_reason=wait_reason,
                failure=failure,
                cancellation_reason=cancellation_reason,
            ),
            step_id=None if step is None else step.step_id,
            wait_reason=wait_reason if phase is RunPhase.WAITING else None,
            step_text_output=observed_step_text_output(step)
            if phase in _STEP_TEXT_OUTPUT_PHASES
            else None,
            cursor=cursor,
        ),
    )
