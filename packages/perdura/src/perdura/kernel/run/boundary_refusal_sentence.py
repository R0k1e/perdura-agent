"""Word a refused Run boundary for its Agent.

The refusing admission point builds this sentence when it makes the refusal
and stores it as the ``StepError.agent_sentence``; every Agent-visible path
reads that field. The developer summary (``boundary_refusal_summary``) is a
separate rendering of the same typed value.

Each held WorkItem is named once by its goal excerpt, which
``build_value_excerpt`` has already quoted. Items that share a next action are
named in one list and the condition is stated once. The sentence states the
condition and the legal moves; it never picks one. The calls each item admits
now are the guide's (``boundary_refusal_guide``).
"""

from __future__ import annotations

from collections.abc import Sequence

from perdura.kernel.run.boundary_refusal import (
    RunBoundaryHeldBy,
    RunBoundaryNextAction,
    RunBoundaryRefusal,
)


def boundary_refusal_sentence(refusal: RunBoundaryRefusal) -> str:
    """What the Agent reads for one refused Run boundary."""

    groups: dict[RunBoundaryNextAction, list[RunBoundaryHeldBy]] = {}
    for held in refusal.held_by:
        groups.setdefault(held.next_action, []).append(held)
    return " ".join(
        _condition_sentence(action, held) for action, held in groups.items()
    )


def _condition_sentence(
    action: RunBoundaryNextAction, held: Sequence[RunBoundaryHeldBy]
) -> str:
    several = len(held) > 1
    subject = f"WorkItem{'s' if several else ''} {_listed([h.goal for h in held])}"
    be = "are" if several else "is"
    them = "them" if several else "it"
    match action:
        case RunBoundaryNextAction.ACTIVE_WITH_NO_WAKER:
            return (
                f"{subject} {be} active and nothing will wake you: register a "
                f"wait on {them}, or complete or cancel {them}. Return ends the "
                "goal only once no WorkItem is open."
            )
        case RunBoundaryNextAction.OPEN_AT_RETURN:
            return (
                f"{subject} {be} still open: return ends the goal only once every "
                "WorkItem is completed or cancelled."
            )
        case RunBoundaryNextAction.NEVER_STARTED:
            was = "were" if several else "was"
            have = "they have" if several else "it has"
            return (
                f"{subject} {was} never started, so {have} nothing to wait on. "
                f"Start {them} before working or waiting, or cancel {them}."
            )


def _listed(goals: Sequence[str]) -> str:
    if len(goals) == 1:
        return goals[0]
    return f"{', '.join(goals[:-1])} and {goals[-1]}"


__all__ = ["boundary_refusal_sentence"]
