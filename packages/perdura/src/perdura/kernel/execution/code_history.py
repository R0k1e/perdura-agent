"""Pure Task-owned Code History state and transition contracts."""

from __future__ import annotations

from itertools import pairwise
from typing import Annotated, Self

from perdura.kernel.execution.code_history_compaction import (
    CompactablePrefixMode,
)
from perdura.kernel.execution.models import (
    StepTerminalKind,
)
from perdura.primitive.identities import StepId, StepSeq
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class CodeHistoryEntry(BaseModel):
    """One exact evicted code-bearing Step retained in prompt context."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: StepId
    step_index: StepSeq
    canonical_code: str = Field(min_length=1)
    terminal_outcome: StepTerminalKind
    # The text beside the call that produced this entry's code, copied from
    # StepExecutionRecord.intent_summary at build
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


__all__ = [
    "CodeHistoryEntry",
    "CodeHistoryState",
]
