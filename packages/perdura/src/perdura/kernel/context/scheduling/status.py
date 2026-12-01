"""Project current scheduling from the owning Context's canonical records."""

from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.final_failure import awaits_system_recovery, run_finally_failed
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import MUTATING_RUN_PHASES


def context_execution_status(state: ContextState) -> ContextExecutionStatus:
    if state.record.paused:
        return ContextExecutionStatus.PAUSED
    runs = [run for run in state.runs if not is_idle_maintenance(run.invocation)]
    if any(run.phase in MUTATING_RUN_PHASES | {RunPhase.QUEUED} for run in runs):
        return ContextExecutionStatus.WORKING
    if runs:
        latest = runs[-1]
        if latest.phase is RunPhase.WAITING:
            return ContextExecutionStatus.WAITING
        # A sandbox failure still owed a recovery is work the runtime resumes.
        if awaits_system_recovery(latest):
            return ContextExecutionStatus.WORKING
        if run_finally_failed(latest):
            return ContextExecutionStatus.FAILED
    return ContextExecutionStatus.IDLE
