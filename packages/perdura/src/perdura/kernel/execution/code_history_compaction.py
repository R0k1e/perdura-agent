"""Closed contracts for one autonomous compactable-prefix replacement.

There is exactly one compactable-prefix authority, and these are its declared
dimensions: which prefix it takes (`CompactionTarget`) and what replaces that
prefix (`CompactionReplacement`). The trigger is deliberately not one of them
-- `max(measured_input_tokens, estimated_input_tokens)` against the model's
context window, or the provider's own overflow rejection, enters the same
remedy in every configuration.

The two dimensions do not combine freely. `CompactablePrefixMode` names the
two configurations a run may hold and derives both dimensions from the name,
so a pairing nothing measures -- a summary that discards Code History, say --
is unrepresentable rather than merely unused. The Code History index belongs
to a bounded window over a retrievable past; every other run summarizes its
transcript.
"""

from __future__ import annotations

from enum import StrEnum, unique
from typing import Self

from perdura.primitive.identities import StepSeq
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# The one name a Compression Step's code assigned its summary to.
COMPRESSION_OUTPUT_NAME = "compressed_code_history"


@unique
class CompactionTarget(StrEnum):
    """Which prefix of a Task's own past one compaction replaces."""

    CODE_HISTORY = "code_history"
    RETAINED_TURNS = "retained_turns"


@unique
class CompactionReplacement(StrEnum):
    """What the replaced prefix leaves behind."""

    RANGE_ANCHORED_INDEX = "range_anchored_index"
    SUMMARY_DISCARD = "summary_discard"


@unique
class CompactablePrefixMode(StrEnum):
    """The named target-and-replacement pairs a run may be configured into."""

    CODE_HISTORY_INDEX = "code_history_index"
    RETAINED_TURNS_SUMMARY = "retained_turns_summary"

    @property
    def target(self) -> CompactionTarget:
        """The prefix this mode takes its source from."""

        return _MODE_TARGET[self]

    @property
    def replacement(self) -> CompactionReplacement:
        """What this mode leaves in place of the prefix it took."""

        return _MODE_REPLACEMENT[self]


_MODE_TARGET: dict[CompactablePrefixMode, CompactionTarget] = {
    CompactablePrefixMode.CODE_HISTORY_INDEX: CompactionTarget.CODE_HISTORY,
    CompactablePrefixMode.RETAINED_TURNS_SUMMARY: CompactionTarget.RETAINED_TURNS,
}

_MODE_REPLACEMENT: dict[CompactablePrefixMode, CompactionReplacement] = {
    CompactablePrefixMode.CODE_HISTORY_INDEX: (
        CompactionReplacement.RANGE_ANCHORED_INDEX
    ),
    CompactablePrefixMode.RETAINED_TURNS_SUMMARY: (
        CompactionReplacement.SUMMARY_DISCARD
    ),
}


class CodeHistorySourceRange(BaseModel):
    """Inclusive canonical Step range represented by one compacted index."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    start_step_index: StepSeq
    end_step_index: StepSeq

    @model_validator(mode="after")
    def _validate_order(self) -> Self:
        if self.start_step_index > self.end_step_index:
            raise ValueError(
                "CodeHistorySourceRange start_step_index must not exceed end_step_index"
            )
        return self


class CodeHistoryCompactionPlan(BaseModel):
    """Persisted exact range and tail policy for one autonomous Step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_step_range: CodeHistorySourceRange
    keep_steps: int = Field(ge=0)
    mode: CompactablePrefixMode
    # The exact character count of the source this plan covers, so a
    # replacement can be required to shorten it whether or not the source is
    # state the reducer holds.
    source_characters: int = Field(ge=0)


class CodeHistoryCompactionResult(BaseModel):
    """Range-anchored Agent result for one atomic prefix replacement."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_step_range: CodeHistorySourceRange
    range_anchored_intent_index: str = Field(min_length=1)

    @field_validator("range_anchored_intent_index")
    @classmethod
    def _require_non_empty_index(cls, value: str) -> str:
        if value.strip() == "":
            raise ValueError(
                "CodeHistoryCompactionResult.range_anchored_intent_index must be "
                "non-empty"
            )
        return value


class CodeHistoryCompactionRequest(BaseModel):
    """Bounded exact source supplied to one autonomous compaction Step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plan: CodeHistoryCompactionPlan
    source_text: str = Field(min_length=1)
    previous_failure: str | None = None


__all__ = [
    "COMPRESSION_OUTPUT_NAME",
    "CodeHistoryCompactionPlan",
    "CodeHistoryCompactionRequest",
    "CodeHistoryCompactionResult",
    "CodeHistorySourceRange",
    "CompactablePrefixMode",
    "CompactionReplacement",
    "CompactionTarget",
]
