"""A conversation long enough for idle Maintenance to fold."""

from __future__ import annotations

from perdura.kernel.config import ExecutionConfig

_FILLER = "Keep these ledger notes for later. "


def worth_folding(request: str) -> str:
    """*request* padded past idle Maintenance's minimum tail size."""

    minimum = ExecutionConfig.model_fields["maintenance_idle_min_tail_chars"].default
    return f"{request}. " + _FILLER * (minimum // len(_FILLER) + 1)
