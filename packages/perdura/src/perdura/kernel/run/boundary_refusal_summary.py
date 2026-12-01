"""Render a refused Run boundary's summary from its typed statement.

``admit_run_boundary`` (kernel/run/boundary_admission.py) decides a
refusal and records it as a ``RunBoundaryRefusal``; this module words it. The
summary is the ``StepError.summary`` the ``step.failed`` fact carries.
"""

from __future__ import annotations

from perdura.kernel.run.boundary_refusal import (
    RunBoundaryHeldBy,
    RunBoundaryKind,
    RunBoundaryNextAction,
    RunBoundaryRefusal,
)

BOUNDARY_HEADLINE = {
    RunBoundaryKind.WAIT: "Run suspension rejected",
    RunBoundaryKind.SUCCEED: "Run completion rejected",
}


def render_refusal_summary(refusal: RunBoundaryRefusal) -> str:
    """Name each holding WorkItem and its next action."""
    headline = BOUNDARY_HEADLINE[refusal.boundary]
    return "\n".join(_held_summary_line(headline, held) for held in refusal.held_by)


def _held_summary_line(headline: str, held: RunBoundaryHeldBy) -> str:
    if held.next_action is RunBoundaryNextAction.ACTIVE_WITH_NO_WAKER:
        return (
            f"{headline}: nothing will wake this Task while WorkItem "
            f"{held.goal} is active. Call its wait(...) to register what it "
            "is blocked on, or its complete() or cancel() to close it, then "
            "suspend."
        )
    if held.next_action is RunBoundaryNextAction.OPEN_AT_RETURN:
        return (
            f"{headline}: WorkItem {held.goal} is still open. Call its "
            "complete() if the work is done, cancel(result='failed', note=...) "
            "if the goal cannot be met, or cancel() if it is no longer wanted, "
            "then return; or register its wait(...) and suspend until it can "
            "finish."
        )
    if held.next_action is RunBoundaryNextAction.NEVER_STARTED:
        return (
            f"{headline}: WorkItem {held.goal} was never started, so it has "
            "nothing to wait on: call its start(), or its cancel()."
        )
    raise ValueError(
        "boundary_refusal_summary.py: no summary is defined for this "
        f"refused WorkItem; next_action={held.next_action.value!r}"
    )


__all__ = [
    "BOUNDARY_HEADLINE",
    "render_refusal_summary",
]
