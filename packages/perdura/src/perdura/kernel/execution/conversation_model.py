"""The model the conversation's latest committed turn ran on."""

from __future__ import annotations

from perdura.kernel.context.state import ContextState


def previous_conversation_model(state: ContextState) -> str | None:
    """The model of the latest committed turn, or None when nothing names one.

    A released request may have recorded none.
    """

    turns = state.code_runs.turns
    return turns[-1].model_id if turns else None


__all__ = ["previous_conversation_model"]
