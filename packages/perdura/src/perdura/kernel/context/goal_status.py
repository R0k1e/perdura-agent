"""The one derivation of a Context goal's status and of the Run that needs a person.

Every reader -- the public result and completion report, an Agent's view of a
Context, the AgentHandle result state, the Agent data plane, the Dashboard,
reclaim and the trajectory export -- asks these functions instead of reading
``goal_outcome`` or a Run phase itself.
"""

from perdura.abi.context import ContextGoalStatus, ContextLifecycle
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.kernel.run.final_failure import run_finally_failed
from perdura.kernel.run.models import RunRecord

_GOAL_FAILURE_CODES = {
    RunFailureClaimOrigin.AGENT_CLAIMED: "run_failure",
    RunFailureClaimOrigin.SYSTEM_LIMIT: "limit_killed",
    RunFailureClaimOrigin.SYSTEM_TERMINAL: "infra_failure",
}


def context_goal_status(state: ContextState) -> ContextGoalStatus:
    """The recorded outcome, or whether a closed Context ended without one."""

    outcome = state.record.goal_outcome
    if outcome is not None:
        return outcome.kind
    if state.record.lifecycle is ContextLifecycle.CLOSED:
        return ContextGoalStatus.CLOSED
    return ContextGoalStatus.PENDING


def goal_failure_code(origin: RunFailureClaimOrigin | None) -> str:
    """The caller-facing code of a failure, from who ended the work.

    A failure with no recorded origin reads as the Agent's own, the one a
    caller cannot retry its way out of by waiting.
    """

    return _GOAL_FAILURE_CODES[
        RunFailureClaimOrigin.AGENT_CLAIMED if origin is None else origin
    ]


def finally_failed_run(state: ContextState) -> RunRecord | None:
    """The latest Run when it finally failed: the stop nothing replaces by itself."""

    latest = state.runs[-1] if state.runs else None
    if latest is None or not run_finally_failed(latest):
        return None
    return latest


def run_needing_attention(state: ContextState) -> RunRecord | None:
    """The finally failed Run a person is shown, if any.

    It is the latest Run when it finally failed and the goal it worked for is
    failed or still pending: a goal that returned does not need
    the person, and a closed one is the person's or an ancestor's own doing.
    Personal's goal never settles, so its failed turn is shown the same way.
    """

    failed = finally_failed_run(state)
    if failed is None or context_goal_status(state) not in {
        ContextGoalStatus.PENDING,
        ContextGoalStatus.FAILED,
    }:
        return None
    return failed


__all__ = [
    "context_goal_status",
    "finally_failed_run",
    "goal_failure_code",
    "run_needing_attention",
]
