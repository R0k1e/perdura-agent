"""Which retained turns keep their own state segment, this admission (APPEND-002/003).

The anchor scan and the visibility rule it feeds are one
cohesive unit that depends only on ``agent_prompt_segments`` (the
``AgentGenerationTurn``/``RetainedStateSegment``/``StateSegmentForm`` carrier
types), never on ``agent_prompt.py`` itself, so the split has one direction --
``agent_prompt`` and ``recorded_prompt`` call into this module, and nothing here calls back.
"""

from __future__ import annotations

from perdura.kernel.execution.agent_prompt_segments import (
    AgentGenerationTurn,
    StateSegmentForm,
)


def newest_full_anchor_index(
    retained_turns: tuple[AgentGenerationTurn, ...],
) -> int | None:
    """The position of the newest retained turn whose segment's form is FULL.

    APPEND-003: selected by form, never by ``state`` merely being present --
    under APPEND-001 every retained turn with a recorded segment carries
    ``state``, whatever that segment's form, so presence alone no longer
    distinguishes a FULL turn. Returns ``None`` when no retained turn's own
    form is FULL, which is also true of every turn when ``retained_turns`` is
    empty.
    """

    for index in range(len(retained_turns) - 1, -1, -1):
        state = retained_turns[index].state
        if state is not None and state.form is StateSegmentForm.FULL:
            return index
    return None


def cleared_before_anchor(
    retained_turns: tuple[AgentGenerationTurn, ...],
    anchor_index: int | None,
) -> tuple[AgentGenerationTurn, ...]:
    """Clear every turn's own segment before the anchor (APPEND-002).

    This is recomputed from this Step's own window-filtered candidates on
    every admission, jump or not -- never performed once, only at the
    Step whose admission first calls for it. A historical turn's own
    ``AgentGenerationTurn`` was built context-free, from that Step's own
    recorded snapshot alone (`run_generation_turns`); if clearing were
    instead a one-time act at the jump-Step, a later Step's independent
    re-derivation of that same historical turn would silently un-clear it a
    Step or two after the jump. Running the same anchor scan here, on every
    Step, is what keeps a jump-orphaned turn cleared for as long as no fresh
    FULL turn has become the newer anchor.

    Every turn at or after ``anchor_index`` keeps its own recorded segment,
    verbatim (APPEND-001). Every turn before it -- and every turn at all,
    when ``anchor_index`` is ``None`` -- has its ``state`` cleared for this
    Step's own snapshot only: a fresh copy, never a mutation of the turn
    `run_generation_turns` built, and never a durable fact recorded
    anywhere beyond this scan's own result.
    """

    if anchor_index is None:
        return tuple(
            turn if turn.state is None else turn.model_copy(update={"state": None})
            for turn in retained_turns
        )
    return tuple(
        turn
        if index >= anchor_index or turn.state is None
        else turn.model_copy(update={"state": None})
        for index, turn in enumerate(retained_turns)
    )


__all__ = [
    "cleared_before_anchor",
    "newest_full_anchor_index",
]
