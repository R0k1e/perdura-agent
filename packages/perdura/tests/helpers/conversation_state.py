"""Hand-built Context states whose Steps form one conversation lineage.

A Context's Steps are numbered by their place in its conversation, across all
of its Runs, and the lineage head names the newest. A fixture that assembles a
state from parts states its Steps in commit order and lets this set the head;
one that also wants the numbers derived from that order asks for them.
"""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.context.conversation_lineage import (
    ConversationHead,
    ConversationLineage,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.run.budget_crossing import ContextBudgetCrossing
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import StepSeq
from pydantic import TypeAdapter


def conversation_of(
    steps: tuple[StepProjection, ...],
    *,
    code_history: CodeHistoryState | None = None,
    latest_window: RetainedTurnWindow | None = None,
    crossings: tuple[ContextBudgetCrossing, ...] = (),
) -> ConversationLineage:
    """The lineage of `steps`: its head at the newest, with this prompt state.

    The window defaults to the newest Step's own. A lineage with no Step holds
    no window or Code History, so those are dropped when `steps` is empty.
    """

    if not steps:
        return ConversationLineage(context_budget_crossings=crossings)
    newest = steps[-1]
    return ConversationLineage(
        head=ConversationHead(
            step_id=newest.step_id, step_seq=newest.seq, run_id=newest.run_id
        ),
        code_history=CodeHistoryState() if code_history is None else code_history,
        latest_window=newest.retained_turn_window
        if latest_window is None
        else latest_window,
        context_budget_crossings=crossings,
    )


def numbered_in_order(
    steps: tuple[StepProjection, ...],
) -> tuple[StepProjection, ...]:
    """`steps` renumbered by their place in the tuple."""

    return tuple(
        step
        if int(step.seq) == position
        else step.model_copy(update={"seq": StepSeq(position)})
        for position, step in enumerate(steps)
    )


def validated_conversation_state(
    state: ContextState, updates: Mapping[str, object]
) -> ContextState:
    """Validate `state` with `updates`, its lineage head set to its newest Step."""

    data = {**state.model_dump(mode="python"), **updates}
    steps = _STEPS.validate_python(data["steps"])
    raw = data.get("conversation")
    lineage = (
        raw
        if isinstance(raw, ConversationLineage)
        else ConversationLineage.model_validate(raw or {})
    )
    data["conversation"] = conversation_of(
        steps,
        code_history=lineage.code_history,
        latest_window=lineage.latest_window,
        crossings=lineage.context_budget_crossings,
    )
    return ContextState.model_validate(data)


_STEPS = TypeAdapter(tuple[StepProjection, ...])


__all__ = ["conversation_of", "numbered_in_order", "validated_conversation_state"]
