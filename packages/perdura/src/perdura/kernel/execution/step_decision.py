"""Closed replayable decisions produced before one Step executes."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import SyscallName
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall

MODEL_INFER_SYSCALL = SyscallName("model.infer")


@unique
class StepCompletionShape(StrEnum):
    """What one live Step completion is, before anything executes."""

    EXECUTE = "execute"
    EXECUTE_FIRST_OF_MANY = "execute_first_of_many"
    NO_CALL = "no_call"
    MALFORMED_CALL = "malformed_call"
    CUT_AT_LIMIT = "cut_at_limit"
    FILTERED = "filtered"


def classify_step_completion(
    completion: ModelCompletion,
    *,
    mode: StepMode,
) -> StepCompletionShape:
    """Classify provider evidence once, independently of Step mode."""

    if completion.finish_reason == "length":
        return StepCompletionShape.CUT_AT_LIMIT
    if completion.finish_reason == "content_filter":
        return StepCompletionShape.FILTERED
    if completion.finish_reason == "max_messages":
        return StepCompletionShape.NO_CALL
    if completion.malformed_call is not None:
        return StepCompletionShape.MALFORMED_CALL
    if completion.tool_calls:
        if len(completion.tool_calls) + len(completion.additional_calls) > 1:
            return StepCompletionShape.EXECUTE_FIRST_OF_MANY
        return StepCompletionShape.EXECUTE
    return StepCompletionShape.NO_CALL


def executed_call(completion: ModelCompletion) -> ModelToolCall | None:
    """The call a Step runs: its completion's first, or None without one.

    The one Step-side answer to which call a reply's Step is. Every reader that
    executes, replays or measures a Step's call reads it here; a later call,
    in `additional_calls` or in a record written before the ABI split them,
    is never executed or replayed. The result states how many did not run.
    """

    return completion.tool_calls[0] if completion.tool_calls else None


__all__ = [
    "MODEL_INFER_SYSCALL",
    "StepCompletionShape",
    "classify_step_completion",
    "executed_call",
]
