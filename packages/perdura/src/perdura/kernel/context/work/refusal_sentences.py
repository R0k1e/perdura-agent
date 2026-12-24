"""The one plain sentence each Agent-correctable Work refusal states.

`WorkRefusal` (state.py) carries the sentence its raise site computes here from
the facts it holds: the WorkItem's goal and its phase.
No sentence names an identifier, a function or a phase repr, and none advises an
action the state forbids: `reopen()` is advised only for a completed item.
"""

from __future__ import annotations

from perdura.abi.execution.expected_failure import quoted_goal
from perdura.kernel.context.work.models import WorkPhase

_ACTIVE_ONLY_CALLS = frozenset({"complete"})


def phase_refusal_sentence(call: str, goal: str, phase: WorkPhase) -> str:
    """`<call>() needs a <state> WorkItem; "<goal>" <what it is instead>.`

    Built only for a phase the call is refused in, so a `ValueError` means the
    caller asked for a refusal the transition table does not make.
    """

    named = quoted_goal(goal)
    if call in _ACTIVE_ONLY_CALLS:
        if phase is WorkPhase.COMPLETED:
            return f"The {call} method needs an open WorkItem; {named} is already completed."
        if phase is WorkPhase.CANCELLED:
            return f"The {call} method needs an open WorkItem; {named} was cancelled."
    elif call == "reopen":
        if phase is WorkPhase.ACTIVE:
            return f"The reopen method needs a completed WorkItem; {named} is already active."
        if phase is WorkPhase.CANCELLED:
            return f"The reopen method needs a completed WorkItem; {named} was cancelled, so new work is a new item."
    elif call == "update":
        if phase is WorkPhase.COMPLETED:
            return f"The update method needs an open WorkItem; {named} is completed -- call await item.reopen() first."
        if phase is WorkPhase.CANCELLED:
            return f"The update method needs an open WorkItem; {named} was cancelled."
    elif call == "cancel":
        if phase is WorkPhase.COMPLETED:
            return f"The cancel method needs an open WorkItem; {named} is already completed."
        if phase is WorkPhase.CANCELLED:
            return f"The cancel method needs an open WorkItem; {named} was already cancelled."
    raise ValueError(
        f"phase_refusal_sentence: {call}() is not refused in phase {phase.value!r}"
    )


def over_long_cancel_note_sentence(goal: str, *, note_chars: int) -> str:
    """A `cancel` refused for an account longer than the bound it may carry."""

    return (
        f"The cancel method refused for {quoted_goal(goal)}: note= is bounded at "
        f"{note_chars} characters, so the account was not committed. Keep the "
        "short account of what it tried and where it got stuck, and put the "
        "detail in a WorkItem ref or a message before cancelling."
    )
