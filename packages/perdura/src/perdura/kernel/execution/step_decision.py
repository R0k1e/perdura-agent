"""Closed replayable decisions produced before one Step executes."""

from __future__ import annotations

from perdura.abi.execution.syscall import SyscallName
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall

MODEL_INFER_SYSCALL = SyscallName("model.infer")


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
    "executed_call",
]
