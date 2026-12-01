"""The one conversation every Run of a Context reads and extends.

A Context's Steps form one ordered lineage across all of its Runs: each Step
is numbered by its place in it, and the newest committed Step is the head.
What describes the prompt -- the retained-turn window last admitted, the Code
History evicted turns left behind, and the budget crossings recorded against
it -- belongs to that lineage, not to the Run that happened to execute a Step.
Order is the commit that advanced the head.
"""

from __future__ import annotations

from typing import Self

from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.execution.code_history import CodeHistoryState
from perdura.kernel.run.budget_crossing import ContextBudgetCrossing
from perdura.primitive.identities import RunId, StepId, StepSeq
from pydantic import BaseModel, ConfigDict, model_validator


class ConversationHead(BaseModel):
    """The newest committed Step of a Context and the Run that executed it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: StepId
    step_seq: StepSeq
    run_id: RunId


class ConversationLineage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    head: ConversationHead | None = None
    code_history: CodeHistoryState = CodeHistoryState()
    latest_window: RetainedTurnWindow | None = None
    context_budget_crossings: tuple[ContextBudgetCrossing, ...] = ()

    @model_validator(mode="after")
    def _require_ordered_crossings(self) -> Self:
        numbers = tuple(
            int(entry.step_index) for entry in self.context_budget_crossings
        )
        if numbers != tuple(sorted(set(numbers))):
            raise ValueError(
                "Conversation budget crossings require ordered unique Step numbers"
            )
        if self.head is None and (
            self.latest_window is not None or self.code_history != CodeHistoryState()
        ):
            raise ValueError("An empty conversation lineage holds no admitted window")
        return self

    def next_step_seq(self) -> StepSeq:
        """The number the next admitted Step of the Context takes."""

        return StepSeq(0 if self.head is None else int(self.head.step_seq) + 1)


__all__ = ["ConversationHead", "ConversationLineage"]
