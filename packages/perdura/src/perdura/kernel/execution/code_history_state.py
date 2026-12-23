"""Run-owned bounded code history and exact-prefix compaction."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.execution.code_history import (
    CodeHistoryState,
    append_code_history_entry,
    apply_compacted_prefix,
)
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionResult,
    CompactablePrefixMode,
)
from perdura.kernel.execution.code_history_entry import code_history_entry_from_step
from perdura.kernel.execution.models import StepTerminalKind
from perdura.primitive.identities import StepSeq

if TYPE_CHECKING:
    from perdura.kernel.run.projections import StepProjection


def advance_code_history_window(
    history: CodeHistoryState,
    *,
    current_step_index: StepSeq,
    retained_turn_window: RetainedTurnWindow,
    steps: tuple[StepProjection, ...],
) -> CodeHistoryState:
    """Append exactly the ended code-bearing Steps evicted by this window.

    A Task whose transcript is summarized keeps what left the window in its
    conversation, where the next summary takes it from.
    """
    indexes = tuple(step.seq for step in steps)
    if indexes != tuple(sorted(set(indexes))):
        raise ValueError("Code history requires strictly ordered Step indexes")
    if history.compacted_prefix_mode is CompactablePrefixMode.RETAINED_TURNS_SUMMARY:
        return history
    floor = retained_turn_window.evicted_before(int(current_step_index))
    if floor is None:
        return history
    for step in steps:
        if (
            history.compacted_until_step_index is not None
            and step.seq <= history.compacted_until_step_index
        ):
            continue
        if step.seq >= floor:
            break
        history = append_code_history_entry(history, code_history_entry_from_step(step))
    return history


def complete_code_history_compaction(
    history: CodeHistoryState, step: StepProjection
) -> CodeHistoryState:
    """Apply the plan frozen on the actual successfully completed compression Step.

    Step-exit admission has already recorded a result that does not shorten
    its target as a failed Step, so a completed one is applied as it stands.
    """
    if (
        step.mode is not StepMode.COMPRESSION
        or step.terminal is None
        or step.terminal.kind is not StepTerminalKind.COMPLETED
    ):
        return history
    plan = step.code_history_compaction
    execution = step.execution
    if (
        plan is None
        or execution is None
        or execution.code_history_compaction_result is None
    ):
        raise ValueError(
            "Completed compression requires its frozen plan, execution and result"
        )
    return apply_compacted_prefix(
        history,
        CodeHistoryCompactionResult(
            source_step_range=plan.source_step_range,
            range_anchored_intent_index=execution.code_history_compaction_result,
        ),
        keep_steps=plan.keep_steps,
        mode=plan.mode,
    )
