"""Closed reasons for a Run idle observation."""

from __future__ import annotations

from enum import StrEnum, unique


@unique
class RunIdleReason(StrEnum):
    """Why the serialized Run boundary is externally idle."""

    WAITING = "waiting"
    PAUSED = "paused"
    COMPLETED = "completed"


__all__ = ["RunIdleReason"]
