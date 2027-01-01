from __future__ import annotations

import math

import pytest
from perdura.abi.execution.deadline import LocalDeadline


def test_idle_only_deadline_has_unbounded_remaining() -> None:
    deadline = LocalDeadline.idle_only()

    assert deadline.is_idle_only
    assert deadline.remaining_seconds(0.0) == math.inf
    assert deadline.transport_timeout_seconds(0.0) is None


def test_idle_only_deadline_rejects_nan_and_negative_infinity() -> None:
    with pytest.raises(ValueError, match="idle-only"):
        LocalDeadline(math.nan)
    with pytest.raises(ValueError, match="idle-only"):
        LocalDeadline(float("-inf"))
