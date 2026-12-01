"""The one compactable-prefix authority, parameterized by target and result.

Every configuration of prefix replacement in this runtime resolves here: the
Code History index of a bounded window over a retrievable past, and the
retained-transcript summary every other run produces instead.
There is one selection rule, one trigger, and one rendering of a plan's exact
source; what varies is which prefix a caller projects into `CompactableSource`
and what the Task's state does with the result (COMPACTION-001).

The trigger is not one of the dimensions. It is the same
`max(measured_input_tokens, estimated_input_tokens)` comparison
the context budget reads, asked once, here.
"""

from __future__ import annotations

from itertools import pairwise
from typing import Self

from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistoryCompactionRequest,
    CodeHistorySourceRange,
    CompactablePrefixMode,
)
from perdura.primitive.identities import StepSeq
from pydantic import BaseModel, ConfigDict, Field, model_validator

_SECTION_SEPARATOR = "\n\n"


class CompactableSourceEntry(BaseModel):
    """One Step of a compactable prefix, already rendered by its own target."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_index: StepSeq
    rendered_text: str = Field(min_length=1)


class CompactableSource(BaseModel):
    """One target's compactable past, as this authority reads it.

    `already_compacted_text` is what an earlier compaction of this same target
    left behind, rendered by that target; it leads the source so a second
    compaction subsumes the first rather than orphaning it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: CompactablePrefixMode
    already_compacted_text: str = ""
    entries: tuple[CompactableSourceEntry, ...] = ()

    @model_validator(mode="after")
    def _require_ordered_entries(self) -> Self:
        indexes = tuple(int(entry.step_index) for entry in self.entries)
        if any(current >= following for current, following in pairwise(indexes)):
            raise ValueError(
                "CompactableSource.entries requires strictly increasing Step "
                f"indexes; indexes={indexes!r}"
            )
        return self


def compaction_budget_crossed(
    *,
    context_window: int,
    context_budget_measured_factor: float,
    context_budget_estimated_factor: float,
    measured_input_tokens: int | None,
    estimated_input_tokens: int,
) -> bool:
    """Whether this Task's next prompt crosses its own token budget.

    ``measured_input_tokens`` (the previous Step's provider-reported
    ``input_tokens``, or ``None`` when no Step has reported one yet) is
    compared against ``context_window * context_budget_measured_factor`` and
    ``estimated_input_tokens`` against
    ``context_window * context_budget_estimated_factor``, independently
    (TOKEN-BUDGET-001, TOKEN-BUDGET-002). A missing measured figure never
    disables the estimated comparison (TOKEN-RATIO-002).
    """

    if context_window < 1:
        raise ValueError(
            "compaction_budget_crossed: context_window must be positive; "
            f"context_window={context_window}"
        )
    if not (0.0 < context_budget_measured_factor <= 1.0):
        raise ValueError(
            "compaction_budget_crossed: context_budget_measured_factor must be "
            f"in (0.0, 1.0]; actual={context_budget_measured_factor}"
        )
    if not (0.0 < context_budget_estimated_factor <= 1.0):
        raise ValueError(
            "compaction_budget_crossed: context_budget_estimated_factor must be "
            f"in (0.0, 1.0]; actual={context_budget_estimated_factor}"
        )
    if measured_input_tokens is not None and measured_input_tokens < 0:
        raise ValueError(
            "compaction_budget_crossed: measured_input_tokens must be "
            f"non-negative; actual={measured_input_tokens}"
        )
    if estimated_input_tokens < 0:
        raise ValueError(
            "compaction_budget_crossed: estimated_input_tokens must be "
            f"non-negative; actual={estimated_input_tokens}"
        )
    measured_over_budget = (
        measured_input_tokens is not None
        and measured_input_tokens > context_window * context_budget_measured_factor
    )
    estimated_over_budget = (
        estimated_input_tokens > context_window * context_budget_estimated_factor
    )
    return measured_over_budget or estimated_over_budget


def plan_compactable_prefix(
    source: CompactableSource,
    *,
    keep_steps: int,
) -> CodeHistoryCompactionPlan | None:
    """Select the exact prefix this source offers, or ``None`` when it has one.

    The prefix always starts at Step 0 and always ends at the last entry
    outside the retained tail, for every target: a compaction that left a hole
    in the middle would make the replacement's stated range a lie.
    """

    if keep_steps < 0:
        raise ValueError(
            "plan_compactable_prefix: keep_steps must be non-negative; "
            f"keep_steps={keep_steps}"
        )
    compactable_count = len(source.entries) - keep_steps
    if compactable_count <= 0:
        return None
    return _plan_for_count(source, keep_steps=keep_steps, count=compactable_count)


def build_compaction_request(
    source: CompactableSource,
    *,
    plan: CodeHistoryCompactionPlan,
) -> CodeHistoryCompactionRequest:
    """Render one plan's exact source text against this source."""

    # Selection happened when the plan was made. A failed Compression Step
    # can add a turn before the same plan is retried; its tail policy must
    # never select a different prefix from that later transcript.
    compactable_prefix = tuple(
        entry
        for entry in source.entries
        if entry.step_index <= plan.source_step_range.end_step_index
    )
    if not compactable_prefix:
        raise ValueError(
            "build_compaction_request: plan has no compactable prefix; "
            f"entry_count={len(source.entries)} keep_steps={plan.keep_steps}"
        )
    if compactable_prefix[-1].step_index != plan.source_step_range.end_step_index:
        raise ValueError(
            "build_compaction_request: source range does not match the "
            "compactable prefix; "
            f"expected_end={int(compactable_prefix[-1].step_index)} "
            f"actual_end={int(plan.source_step_range.end_step_index)}"
        )
    return CodeHistoryCompactionRequest(
        plan=plan,
        source_text=_render_source(source, prefix=compactable_prefix),
    )


def _plan_for_count(
    source: CompactableSource,
    *,
    keep_steps: int,
    count: int,
) -> CodeHistoryCompactionPlan:
    prefix = source.entries[:count]
    return CodeHistoryCompactionPlan(
        source_step_range=CodeHistorySourceRange(
            start_step_index=StepSeq(0),
            end_step_index=prefix[-1].step_index,
        ),
        keep_steps=keep_steps,
        mode=source.mode,
        source_characters=len(_render_source(source, prefix=prefix)),
    )


def _render_source(
    source: CompactableSource,
    *,
    prefix: tuple[CompactableSourceEntry, ...],
) -> str:
    sections: list[str] = []
    if source.already_compacted_text:
        sections.append(source.already_compacted_text)
    sections.extend(entry.rendered_text for entry in prefix)
    return _SECTION_SEPARATOR.join(sections)


__all__ = [
    "CompactableSource",
    "CompactableSourceEntry",
    "build_compaction_request",
    "compaction_budget_crossed",
    "plan_compactable_prefix",
]
