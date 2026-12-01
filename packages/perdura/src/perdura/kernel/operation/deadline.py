"""One immutable absolute deadline shared by an operation pipeline."""

from __future__ import annotations

import math

import anyio
from perdura.abi.execution.deadline import LocalDeadline
from perdura.primitive.identities import OccurredAt
from pydantic import BaseModel, ConfigDict, field_validator


class OperationDeadline(BaseModel):
    """A UTC deadline converted to local monotonic cancellation at each boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    deadline_at: OccurredAt

    @field_validator("deadline_at")
    @classmethod
    def _require_finite_deadline(cls, value: OccurredAt) -> OccurredAt:
        if not math.isfinite(value):
            raise ValueError(
                "OperationDeadline.deadline_at: expected a finite UTC timestamp; "
                f"deadline_at={value!r}"
            )
        return value

    def remaining_seconds(self, observed_at: OccurredAt) -> float:
        return max(0.0, float(self.deadline_at) - float(observed_at))


def create_local_deadline(timeout_seconds: float) -> LocalDeadline:
    """Create a deadline at an outer use-case boundary from validated input."""

    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise ValueError(
            "create_local_deadline: timeout_seconds must be positive and finite; "
            f"timeout_seconds={timeout_seconds!r}"
        )
    return LocalDeadline(anyio.current_time() + timeout_seconds)


__all__ = ["LocalDeadline", "OperationDeadline", "create_local_deadline"]
