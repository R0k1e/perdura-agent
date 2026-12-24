"""What a Context is doing now, read from its rows."""

from perdura.abi.context import ContextExecutionStatus
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.context.rows import INFERENCE, context_of
from perdura.kernel.messaging.rows import RowPage, RowReader


def context_execution_status(rows: RowReader) -> ContextExecutionStatus:
    if context_of(rows).paused:
        return ContextExecutionStatus.PAUSED
    if any(not running.maintenance for running in rows.where(INFERENCE, "live", "1")):
        return ContextExecutionStatus.WORKING
    ended = rows.page(
        INFERENCE, RowPage(lookup=("ended_turn", "1"), limit=1, newest_first=True)
    )
    if any(
        last.lifecycle is not None and last.lifecycle.phase is InferencePhase.FAILED
        for _number, last in ended
    ):
        return ContextExecutionStatus.FAILED
    return ContextExecutionStatus.IDLE


__all__ = ["context_execution_status"]
