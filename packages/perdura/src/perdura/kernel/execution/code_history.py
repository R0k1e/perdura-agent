"""Pure Task-owned Code History state and transition contracts."""

from __future__ import annotations

from itertools import pairwise
from typing import Annotated, Self

from perdura.kernel.execution.code_history_compaction import (
    CodeHistoryCompactionResult,
    CompactablePrefixMode,
)
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.primitive.identities import StepId, StepSeq
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class CompactionSourceChanged(ValueError):
    """The frozen prefix can no longer be applied to current history."""


class CodeHistoryEntry(BaseModel):
    """One exact evicted code-bearing Step retained in prompt context."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: StepId
    step_index: StepSeq
    canonical_code: str = Field(min_length=1)
    terminal_outcome: StepTerminalKind
    # ParsedAgentCompletion.summary for the completion that produced this
    # entry's code, copied from StepExecutionRecord.intent_summary at build
    # time. None means no intent line was recorded, which is permitted.
    intent_summary: str | None = None
    failure_location: str | None = None
    # StepError.summary for a failed entry, copied from the Step projection at
    # build time. Display text: escaped to one line by to_single_line before
    # the entry is built, since StepError.summary (str(error)) can be
    # multi-line and this renders as a single `#` comment line. None on a
    # failed entry means the build that appended it recorded no reason, which
    # only a build older than this field can have done.
    failure_summary: str | None = None
    # How many of canonical_code's lines ran before the raise, recorded when
    # the entry is built (never a copy of canonical_code itself). None means
    # the failure location carried no line number and no boundary is drawn;
    # 0 means the boundary is drawn above the first line.
    executed_line_count: Annotated[int, Field(ge=0)] | None = None

    @field_validator("canonical_code")
    @classmethod
    def _require_canonical_code(cls, value: str) -> str:
        if value.strip() == "":
            raise ValueError("CodeHistoryEntry.canonical_code must be non-empty")
        return value

    @field_validator("failure_location")
    @classmethod
    def _require_failure_location(cls, value: str | None) -> str | None:
        if value is not None and value.strip() == "":
            raise ValueError(
                "CodeHistoryEntry.failure_location must be non-empty when present"
            )
        return value

    @field_validator("failure_summary")
    @classmethod
    def _require_failure_summary(cls, value: str | None) -> str | None:
        if value is not None and value.strip() == "":
            raise ValueError(
                "CodeHistoryEntry.failure_summary must be non-empty when present"
            )
        return value

    @model_validator(mode="after")
    def _validate_terminal_payload(self) -> Self:
        if self.terminal_outcome is StepTerminalKind.COMPLETED:
            if (
                self.failure_location is not None
                or self.executed_line_count is not None
                or self.failure_summary is not None
            ):
                raise ValueError(
                    "CodeHistoryEntry completed entry forbids failure fields"
                )
            return self
        if self.terminal_outcome is StepTerminalKind.FAILED:
            if self.failure_location is None:
                raise ValueError(
                    "CodeHistoryEntry failed entry requires failure_location"
                )
            # executed_line_count may be None: the failure location can carry
            # no line number, which is a legitimate unknown, not an error.
            # failure_summary may be None: an entry appended before the reason
            # was recorded has none, and requiring it here would ask stored
            # bytes for a field the build that wrote them never held.
            return self
        raise ValueError(
            "CodeHistoryEntry.terminal_outcome must be completed or failed"
        )


class CodeHistoryState(BaseModel):
    """Bounded prompt-context state owned by one Task.

    One state for both compaction targets. The complete runtime evicts
    code-bearing Steps into `raw_tail` and replaces its prefix with a
    range-anchored index; a run that summarizes its transcript keeps what
    leaves its window in the conversation, so `raw_tail` stays empty and
    `compacted_text` holds the summary that replaced the transcript's prefix
    instead.
    `compacted_prefix_mode` is what says which of the two `compacted_text` is,
    so no reader has to infer it from an empty tail (COMPACTION-001).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    compacted_text: str = ""
    compacted_until_step_index: StepSeq | None = None
    raw_tail: tuple[CodeHistoryEntry, ...] = ()
    compacted_prefix_mode: CompactablePrefixMode = (
        CompactablePrefixMode.CODE_HISTORY_INDEX
    )

    @model_validator(mode="after")
    def _validate_state(self) -> Self:
        compacted_text_present = self.compacted_text != ""
        if (
            not compacted_text_present
            and self.compacted_prefix_mode
            is not CompactablePrefixMode.CODE_HISTORY_INDEX
        ):
            raise ValueError(
                "CodeHistoryState.compacted_prefix_mode names what compacted_text "
                "is, so a state that has compacted nothing cannot state one; "
                f"mode={self.compacted_prefix_mode.value!r}"
            )
        if (
            self.raw_tail
            and self.compacted_prefix_mode
            is CompactablePrefixMode.RETAINED_TURNS_SUMMARY
        ):
            raise ValueError(
                "CodeHistoryState: a summarized transcript keeps what leaves "
                "its window in the conversation, not in the raw tail; "
                f"raw_count={len(self.raw_tail)}"
            )
        compacted_cursor_present = self.compacted_until_step_index is not None
        if compacted_text_present != compacted_cursor_present:
            raise ValueError(
                "CodeHistoryState compacted_text and compacted cursor must both be "
                "absent or present"
            )
        if compacted_text_present and self.compacted_text.strip() == "":
            raise ValueError(
                "CodeHistoryState.compacted_text must be non-empty when present"
            )

        indexes = tuple(int(entry.step_index) for entry in self.raw_tail)
        if any(current >= following for current, following in pairwise(indexes)):
            raise ValueError(
                "CodeHistoryState.raw_tail Step indexes must be strictly increasing"
            )
        step_ids = tuple(entry.step_id for entry in self.raw_tail)
        if len(step_ids) != len(set(step_ids)):
            raise ValueError("CodeHistoryState.raw_tail StepIds must be unique")
        if self.compacted_until_step_index is not None and any(
            entry.step_index <= self.compacted_until_step_index
            for entry in self.raw_tail
        ):
            raise ValueError(
                "CodeHistoryState.raw_tail entries must be after compacted cursor"
            )
        return self


def append_code_history_entry(
    state: CodeHistoryState,
    entry: CodeHistoryEntry | None,
) -> CodeHistoryState:
    """Append one eligible entry idempotently; ``None`` represents no code."""
    if entry is None:
        return state
    for existing in state.raw_tail:
        identity_matches = (
            existing.step_id == entry.step_id or existing.step_index == entry.step_index
        )
        if not identity_matches:
            continue
        if existing == entry:
            return state
        raise ValueError(
            "append_code_history_entry: conflicting duplicate Step identity; "
            f"step_id={entry.step_id!r} step_index={int(entry.step_index)}"
        )
    if state.compacted_until_step_index is not None:
        if entry.step_index <= state.compacted_until_step_index:
            raise ValueError(
                "append_code_history_entry: Step index must be after compacted "
                f"cursor; step_index={int(entry.step_index)} "
                f"cursor={int(state.compacted_until_step_index)}"
            )
    if state.raw_tail and entry.step_index <= state.raw_tail[-1].step_index:
        raise ValueError(
            "append_code_history_entry: Step indexes must be strictly increasing; "
            f"previous={int(state.raw_tail[-1].step_index)} "
            f"received={int(entry.step_index)}"
        )
    return CodeHistoryState(
        compacted_text=state.compacted_text,
        compacted_until_step_index=state.compacted_until_step_index,
        raw_tail=(*state.raw_tail, entry),
        compacted_prefix_mode=state.compacted_prefix_mode,
    )


def apply_compacted_prefix(
    state: CodeHistoryState,
    result: CodeHistoryCompactionResult,
    *,
    keep_steps: int,
    mode: CompactablePrefixMode,
) -> CodeHistoryState:
    """Atomically replace one target's compactable prefix with its result.

    The Code History target replaces a prefix of the raw tail it holds. The
    retained-transcript target's turns live in the Task's Step log, not in
    this state, so it advances the cursor and keeps only the summary, which
    is what makes the replaced turns unrecoverable to the Agent.
    """

    if mode is CompactablePrefixMode.CODE_HISTORY_INDEX:
        return apply_code_history_compaction(state, result, keep_steps=keep_steps)
    return _apply_retained_turns_summary(state, result)


def _apply_retained_turns_summary(
    state: CodeHistoryState,
    result: CodeHistoryCompactionResult,
) -> CodeHistoryState:
    end_step_index = result.source_step_range.end_step_index
    # A floor that advanced before the first summary left raw entries; the
    # summary's source is the conversation, which still held their turns, so
    # it subsumes every entry it covers.
    if any(entry.step_index > end_step_index for entry in state.raw_tail):
        raise CompactionSourceChanged(
            "apply_compacted_prefix: a summary must cover every Step already "
            "evicted into the raw tail; "
            f"last_raw={int(state.raw_tail[-1].step_index)} "
            f"received={int(end_step_index)}"
        )
    if (
        state.compacted_until_step_index is not None
        and end_step_index <= state.compacted_until_step_index
    ):
        raise CompactionSourceChanged(
            "apply_compacted_prefix: source range must advance compacted cursor; "
            f"cursor={int(state.compacted_until_step_index)} "
            f"received={int(end_step_index)}"
        )
    return CodeHistoryState(
        compacted_text=result.range_anchored_intent_index,
        compacted_until_step_index=end_step_index,
        raw_tail=(),
        compacted_prefix_mode=CompactablePrefixMode.RETAINED_TURNS_SUMMARY,
    )


def apply_code_history_compaction(
    state: CodeHistoryState,
    result: CodeHistoryCompactionResult,
    *,
    keep_steps: int,
) -> CodeHistoryState:
    """Atomically replace the exact compactable raw prefix with one index."""
    if keep_steps < 0:
        raise ValueError(
            "apply_code_history_compaction: keep_steps must be non-negative; "
            f"received={keep_steps}"
        )
    compactable_count = len(state.raw_tail) - keep_steps
    if compactable_count <= 0:
        raise CompactionSourceChanged(
            "apply_code_history_compaction: expected a non-empty compactable prefix; "
            f"raw_count={len(state.raw_tail)} keep_steps={keep_steps}"
        )
    source_range = result.source_step_range
    if source_range.start_step_index != StepSeq(0):
        raise ValueError(
            "apply_code_history_compaction: source range must start at Step 0; "
            f"received={int(source_range.start_step_index)}"
        )
    expected_end = source_range.end_step_index
    # The admitted plan owns the end of its source. A later window advance
    # can append entries while that plan is pending.
    compacted_count = next(
        (
            index
            for index, entry in enumerate(state.raw_tail[:compactable_count], 1)
            if entry.step_index == expected_end
        ),
        None,
    )
    if compacted_count is None:
        raise CompactionSourceChanged(
            "apply_code_history_compaction: source range end must identify a "
            "compactable raw Step; "
            f"received={int(expected_end)}"
        )
    if (
        state.compacted_until_step_index is not None
        and expected_end <= state.compacted_until_step_index
    ):
        raise CompactionSourceChanged(
            "apply_code_history_compaction: source range must advance compacted "
            f"cursor; cursor={int(state.compacted_until_step_index)} "
            f"received={int(expected_end)}"
        )
    return CodeHistoryState(
        compacted_text=result.range_anchored_intent_index,
        compacted_until_step_index=expected_end,
        raw_tail=state.raw_tail[compacted_count:],
        compacted_prefix_mode=CompactablePrefixMode.CODE_HISTORY_INDEX,
    )


__all__ = [
    "CodeHistoryEntry",
    "CodeHistoryState",
    "CompactionSourceChanged",
    "append_code_history_entry",
    "apply_code_history_compaction",
    "apply_compacted_prefix",
]
