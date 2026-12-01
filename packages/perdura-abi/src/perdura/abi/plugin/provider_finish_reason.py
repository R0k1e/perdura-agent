"""Canonical finish reasons shared by provider admission and output policy."""

from __future__ import annotations

_FINISH_REASON_ALIASES = {
    "completed": "stop",
    "end_turn": "stop",
    "max_tokens": "length",
    "model_context_window_exceeded": "length",
}


def normalize_finish_reason(raw_finish_reason: str) -> str:
    """Project a provider's finish reason onto the inference vocabulary."""
    if not raw_finish_reason:
        return "stop"
    return _FINISH_REASON_ALIASES.get(raw_finish_reason, raw_finish_reason)
