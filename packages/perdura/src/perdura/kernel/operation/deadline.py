"""One immutable absolute deadline shared by an operation pipeline."""

from __future__ import annotations

import math

import anyio
from perdura.abi.execution.deadline import LocalDeadline


def create_local_deadline(timeout_seconds: float) -> LocalDeadline:
    """Create a deadline at an outer use-case boundary from validated input."""

    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError(
            "create_local_deadline: timeout_seconds must be positive and finite; "
            f"timeout_seconds={timeout_seconds!r}"
        )
    return LocalDeadline(anyio.current_time() + timeout_seconds)


__all__ = ["LocalDeadline", "create_local_deadline"]
