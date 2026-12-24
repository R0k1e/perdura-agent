"""Current source authority for a recorded pre-effect operation wait."""

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationPhase, OperationRecord
from perdura.kernel.context.operation_source import calling_code
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id


def authorization_wait_resumable(
    state: ContextState, operation: OperationRecord
) -> bool:
    """A pre-effect wait whose Context, origin and goal can still continue it.

    The originating Step or CodeRun may already be settled. Lost Python is not
    resumed; the operation itself is the durable caller. A paused, cancelled,
    closed or replaced goal is not.
    """

    authorization = operation.authorization
    if authorization is None or operation.phase is not OperationPhase.REQUEST_COMMITTED:
        return False
    if operation.run_id is None:
        return calling_code(state, operation) is not None
    record = state.record
    if (
        record.lifecycle is not ContextLifecycle.OPEN
        or record.opened_message_id is None
        or record.paused
        or record.permission_goal_epoch != authorization.goal_epoch
    ):
        return False
    try:
        run = run_by_id(state, operation.run_id)
    except ValueError:
        return False
    return (
        run.permission_goal_epoch == authorization.goal_epoch
        and run.phase is RunPhase.RUNNING
        and not run.pause_requested
        and run.cancellation_mode is None
        and run.cancellation_reason is None
        and run.error is None
    )
