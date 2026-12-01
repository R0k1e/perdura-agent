"""Pre-execution cancellation from the Run's canonical request."""

from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.execution.directives import StepExecutionReport
from perdura.kernel.execution.models import StepCancelledExit, StepExitKind
from perdura.kernel.run.commands import RunContinue
from perdura.kernel.run.models import RunRecord


def cancelled_step_report(run: RunRecord) -> StepExecutionReport | None:
    if run.phase not in {RunPhase.CANCELLING, RunPhase.CANCELLED}:
        return None
    if run.cancellation_reason is None or run.cancellation_mode is None:
        raise ValueError("A cancelling Run requires its canonical cancellation facts")
    return StepExecutionReport(
        exit=StepCancelledExit(
            kind=StepExitKind.CANCELLED,
            reason=run.cancellation_reason,
            mode=run.cancellation_mode,
            mode_origin=run.cancellation_mode_origin,
        ),
        transition=RunContinue(),
    )
