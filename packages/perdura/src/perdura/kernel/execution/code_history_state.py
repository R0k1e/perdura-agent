"""Run-owned bounded code history and exact-prefix compaction."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.kernel.execution.code_history import (
    CodeHistoryEntry,
    CodeHistoryState,
    append_code_history_entry,
    apply_compacted_prefix,
)
from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionPlan,
    CodeHistoryCompactionResult,
    CompactablePrefixMode,
    CompactionTarget,
)
from perdura.kernel.execution.code_history_entry import code_history_entry_from_step
from perdura.kernel.execution.compactable_prefix import (
    CompactableSource,
    CompactableSourceEntry,
)
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.execution.observation_render import (
    VALUE_EXCERPT_CHARS,
    to_single_line,
    trunc_repr,
)
from perdura.primitive.identities import StepSeq
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from perdura.kernel.run.projections import StepProjection

_UNRECORDED_FAILURE_REASON = "reason not recorded"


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


class CompactionNotShorter(BaseModel):
    """A compaction result that did not shorten the target it would replace.

    The lengths are those of whichever source the target has: the complete
    rendered Code History for the Code History target, and the planned source
    against the result for the retained-transcript target.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    target: CompactionTarget
    before_characters: int = Field(ge=0)
    after_characters: int = Field(ge=0)


def compacted_code_history(
    history: CodeHistoryState,
    *,
    plan: CodeHistoryCompactionPlan,
    compacted_text: str,
) -> CodeHistoryState | CompactionNotShorter:
    """Apply one compaction result, or state that it did not shorten its target.

    The one strictly-shorter rule. The Code History target holds its own
    source in Run state, so the complete rendering before and after is
    compared. The retained-transcript target's source is the conversation,
    which this state never held, so the result is compared against the source
    size the plan recorded when it selected the prefix.
    """

    if not compacted_text.strip():
        raise ValueError(
            "compacted_code_history: a compaction result must be non-empty text"
        )
    compacted = apply_compacted_prefix(
        history,
        CodeHistoryCompactionResult(
            source_step_range=plan.source_step_range,
            range_anchored_intent_index=compacted_text,
        ),
        keep_steps=plan.keep_steps,
        mode=plan.mode,
    )
    if plan.mode.target is CompactionTarget.CODE_HISTORY:
        before = len(render_code_history(history) or "")
        after = len(render_code_history(compacted) or "")
    else:
        before = plan.source_characters
        after = len(compacted_text)
    if after >= before:
        return CompactionNotShorter(
            target=plan.mode.target,
            before_characters=before,
            after_characters=after,
        )
    return compacted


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


def render_code_history(state: CodeHistoryState) -> str | None:
    """Render bounded persisted state without scanning the canonical Step log.

    Comment line plus canonical code, one entry after another. Appending an
    entry extends the whole string, so the rendering through Step N is a
    byte-identical prefix of the rendering through Step N+1. Compaction
    still replaces a compactable prefix.
    """
    parts: list[str] = []
    if (
        state.compacted_until_step_index is not None
        and state.compacted_prefix_mode is CompactablePrefixMode.CODE_HISTORY_INDEX
    ):
        parts.append(
            _compacted_section_text(
                compacted_until_step_index=state.compacted_until_step_index,
                compacted_text=state.compacted_text,
            )
        )
    parts.extend(_render_entry(entry) for entry in state.raw_tail)
    if not parts:
        return None
    return "\n\n".join(parts)


def render_compacted_transcript(state: CodeHistoryState) -> str | None:
    """Render the summary that replaced this Task's own conversation prefix.

    Not code: what was compacted here is the Agent's own turns, and
    rendering it as code would present a conversation summary as an action
    the Task took.
    """

    if state.compacted_prefix_mode is not CompactablePrefixMode.RETAINED_TURNS_SUMMARY:
        return None
    cursor = state.compacted_until_step_index
    if cursor is None:
        return None
    header = f"# Compacted Steps 0-{int(cursor)} (Agent-authored summary)"
    return f"{header}\n{state.compacted_text}"


def _compacted_section_text(
    *,
    compacted_until_step_index: StepSeq,
    compacted_text: str,
) -> str:
    # The header states the block's author, not only the operation that
    # produced it: this text is the Agent's own summary, rendered back
    # beside the runtime-recorded raw entries below, and a reader must be
    # able to tell the two apart without inferring it from prose
    # (AUTHORED-PROVENANCE-001).
    header = (
        f"# Compacted Steps 0-{int(compacted_until_step_index)} "
        "(Agent-authored summary)"
    )
    body = "\n".join(
        f"# {line}" if line else "#" for line in compacted_text.splitlines()
    )
    return f"{header}\n{body}"


def code_history_compactable_source(state: CodeHistoryState) -> CompactableSource:
    """Project one Task's Code History as the shared authority reads it."""

    already_compacted_text = (
        ""
        if state.compacted_until_step_index is None
        else _compacted_section_text(
            compacted_until_step_index=state.compacted_until_step_index,
            compacted_text=state.compacted_text,
        )
    )
    return CompactableSource(
        mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
        already_compacted_text=already_compacted_text,
        entries=tuple(
            CompactableSourceEntry(
                step_index=entry.step_index,
                rendered_text=_render_entry(entry),
            )
            for entry in state.raw_tail
        ),
    )


def _render_entry(entry: CodeHistoryEntry) -> str:
    """One comment line stating what this Step was and did, then its code."""

    header = f"# Step {int(entry.step_index)}  {entry.terminal_outcome.value}"
    if entry.failure_location is not None:
        header = f"{header}  {_failure_text(entry)}"
    if entry.intent_summary is not None:
        # step_index/terminal_outcome and the failure are runtime-recorded;
        # intent_summary is the Agent's own parsed completion summary. The
        # marker keeps the authored half distinguishable from the recorded
        # half on this one line (AUTHORED-PROVENANCE-001).
        # The summary may span lines; the header is one comment line, so it is
        # escaped and bounded here while the entry keeps it verbatim.
        intent = trunc_repr(to_single_line(entry.intent_summary), VALUE_EXCERPT_CHARS)
        header = f"{header}  | Agent-authored: {intent}"
    return "\n".join((header, _code_with_executed_boundary(entry)))


def _failure_text(entry: CodeHistoryEntry) -> str:
    """State where a failed Step stopped, and why when a reason was recorded."""

    reason = entry.failure_summary or _UNRECORDED_FAILURE_REASON
    return f"{reason}  ({entry.failure_location})"


def _code_with_executed_boundary(entry: CodeHistoryEntry) -> str:
    # None: the failure location carried no line number, so no position is
    # known to draw a boundary at.
    if entry.executed_line_count is None:
        return entry.canonical_code
    # The raising line was reached -- it ran and threw -- so it sits above the
    # boundary with every other line that ran; only lines that never started
    # sit below. executed_line_count counts lines that ran to completion
    # before it, so the raising line itself is one further.
    reached = entry.executed_line_count + 1
    code_lines = entry.canonical_code.splitlines()
    boundary = f"#   ── line {reached} raised; nothing below it ran ──"
    return "\n".join((*code_lines[:reached], boundary, *code_lines[reached:]))
