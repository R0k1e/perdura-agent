"""The one plain sentence each Agent-correctable Work refusal states.

`WorkRefusal` (state.py) carries the sentence its raise site computes here from
the facts it holds: the WorkItem's goal and its phase.
No sentence names an identifier, a function or a phase repr, and none advises an
action the state forbids: `start()` is advised only for a ready item.
"""

from __future__ import annotations

from perdura.abi.execution.expected_failure import quoted_goal
from perdura.kernel.context.work.models import WorkPhase

_ACTIVE_ONLY_CALLS = frozenset({"wait", "withdraw", "complete"})


def phase_refusal_sentence(call: str, goal: str, phase: WorkPhase) -> str:
    """`<call>() needs a <state> WorkItem; "<goal>" <what it is instead>.`

    Built only for a phase the call is refused in, so a `ValueError` means the
    caller asked for a refusal the transition table does not make.
    """

    named = quoted_goal(goal)
    if call in _ACTIVE_ONLY_CALLS:
        if phase is WorkPhase.READY:
            return f"The {call} method needs a started WorkItem; {named} is ready -- call await item.start() first."
        if phase is WorkPhase.COMPLETED:
            return f"The {call} method needs a started WorkItem; {named} is already completed."
        if phase is WorkPhase.CANCELLED:
            return f"The {call} method needs a started WorkItem; {named} was cancelled."
    elif call == "start":
        if phase is WorkPhase.ACTIVE:
            return f"The start method needs a ready or completed WorkItem; {named} is already active."
        if phase is WorkPhase.CANCELLED:
            return f"The start method needs a ready or completed WorkItem; {named} was cancelled."
    elif call == "update":
        if phase is WorkPhase.COMPLETED:
            return f"The update method needs an open WorkItem; {named} is completed -- call await item.start() first."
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


def failed_cancel_without_a_note_sentence(goal: str, *, note_chars: int) -> str:
    """A `cancel(result='failed')` refused for the account it does not carry.

    The one thing the Agent must supply, and the call that means the other
    outcome instead: a `failed` cancel is a claim the runtime commits as
    durable evidence, so it is not accepted bare.
    """

    return (
        f"The cancel method refused for {quoted_goal(goal)}: result='failed' says the work "
        "was attempted and the goal was not met, so note= must carry your short "
        f"account of what it tried and where it got stuck, at most {note_chars} "
        "characters. Call await item.cancel() with no argument if the work is simply no "
        "longer wanted."
    )


def over_long_cancel_note_sentence(goal: str, *, note_chars: int) -> str:
    """A `cancel` refused for an account longer than the bound it may carry."""

    return (
        f"The cancel method refused for {quoted_goal(goal)}: note= is bounded at "
        f"{note_chars} characters, so the account was not committed. Keep the "
        "short account of what it tried and where it got stuck, and put the "
        "detail in a WorkItem ref or a message before cancelling."
    )


def complete_while_waiting_sentence(goal: str) -> str:
    return (
        f"The complete method refused for {quoted_goal(goal)}: it still holds an unresolved "
        "wait; call await item.withdraw() on the held WorkItem or let it resolve first."
    )


UNCONSTRAINED_WAIT_SENTENCE = (
    "A wait on a message needs a ReplyAnchor target; without one it can "
    "resolve on this Task's own tool result. Name the ReplyAnchor of the "
    "interaction or message you are waiting on; cel_condition narrows that "
    "wait and cannot stand alone."
)


def unresolvable_operation_sentence(goal: str, *, foreign: bool) -> str:
    cause = "belongs to another Task" if foreign else "is unknown"
    return f"The wait method refused for {quoted_goal(goal)}: an awaited operation {cause}."
