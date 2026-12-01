"""Project the sole Context goal outcome and its recorded inference usage.

The public result, the completion report and the trajectory export read this
one projection, so each states the same status and error for the same state.
"""

from perdura.abi.context import ContextGoalStatus
from perdura.contracts.context_goal import (
    ContextGoalError,
    ContextGoalErrorCode,
    ContextGoalResultView,
)
from perdura.kernel.context.goal import ContextGoalFailed, ContextGoalReturned
from perdura.kernel.context.goal_status import (
    context_goal_status,
    finally_failed_run,
    goal_failure_code,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.usage import iter_inference_usage, total_usage
from perdura.kernel.run.models import RunRecord


def finally_failed_execution_error(state: ContextState) -> ContextGoalError | None:
    """Why the latest execution finally failed, when it did."""

    failed = finally_failed_run(state)
    return None if failed is None else _run_error(failed)


def _run_error(run: RunRecord) -> ContextGoalError:
    return ContextGoalError(
        code=ContextGoalErrorCode(goal_failure_code(run.failure_claim_origin)),
        message="Execution failed without a typed error"
        if run.error is None
        else run.error.developer.summary,
    )


def project_context_goal(state: ContextState) -> ContextGoalResultView:
    """The goal's status, value and error.

    A failed goal states its recorded failure. A goal still pending whose
    latest execution finally failed -- Personal's, whose goal never settles --
    states that execution's error, since nothing runs for it until new input.
    """

    outcome = state.record.goal_outcome
    status = context_goal_status(state)
    usage = total_usage(
        tuple(
            record.usage
            for record in iter_inference_usage(state, state.record.context_id)
        )
        + tuple(entry.record.usage for entry in state.run_names)
    )
    output = None
    error = None
    if isinstance(outcome, ContextGoalReturned):
        output = (
            outcome.excerpt
            if outcome.public_projection is None
            else outcome.public_projection.value
        )
    elif isinstance(outcome, ContextGoalFailed):
        error = ContextGoalError(
            code=ContextGoalErrorCode(goal_failure_code(outcome.origin)),
            message=outcome.error.developer.summary,
        )
    elif status is ContextGoalStatus.PENDING:
        error = finally_failed_execution_error(state)
    return ContextGoalResultView(
        context_id=state.record.context_id,
        status=status,
        output=output,
        error=error,
        usage=usage,
    )
