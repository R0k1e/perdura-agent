"""What a Context is doing now, read from its rows."""

from perdura.abi.context import ContextExecutionStatus
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.rows import (
    active_inference,
    context_of,
    last_ended_turn,
)
from perdura.kernel.messaging.rows import RowReader


def context_execution_status(rows: RowReader) -> ContextExecutionStatus:
    if context_of(rows).paused:
        return ContextExecutionStatus.PAUSED
    running = active_inference(rows)
    if running is not None and not running.maintenance:
        return ContextExecutionStatus.WORKING
    last = last_ended_turn(rows)
    if (
        last is not None
        and last.lifecycle is not None
        and last.lifecycle.phase is InferencePhase.FAILED
    ):
        return ContextExecutionStatus.FAILED
    return ContextExecutionStatus.IDLE


__all__ = ["context_execution_status"]
