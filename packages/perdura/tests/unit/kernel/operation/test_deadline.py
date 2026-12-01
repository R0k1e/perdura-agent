from __future__ import annotations

import math

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.deadline import LocalDeadline
from perdura.kernel.operation.deadline import OperationDeadline
from perdura.primitive.identities import OccurredAt


@given(
    deadline_at=st.floats(min_value=0, max_value=1_000_000, allow_nan=False),
    earlier=st.floats(min_value=0, max_value=1_000_000, allow_nan=False),
    later=st.floats(min_value=0, max_value=1_000_000, allow_nan=False),
)
def test_remaining_budget_is_non_increasing(
    deadline_at: float,
    earlier: float,
    later: float,
) -> None:
    first = min(earlier, later)
    second = max(earlier, later)
    deadline = OperationDeadline(deadline_at=OccurredAt(deadline_at))

    first_remaining = deadline.remaining_seconds(OccurredAt(first))
    second_remaining = deadline.remaining_seconds(OccurredAt(second))

    assert second_remaining <= first_remaining


@given(
    deadline_at=st.floats(min_value=0, max_value=1_000_000, allow_nan=False),
    elapsed=st.floats(min_value=0, max_value=1_000_000, allow_nan=False),
)
def test_expired_deadline_has_zero_remaining_budget(
    deadline_at: float,
    elapsed: float,
) -> None:
    deadline = OperationDeadline(deadline_at=OccurredAt(deadline_at))
    observed_at = OccurredAt(deadline_at + elapsed)

    assert deadline.remaining_seconds(observed_at) == 0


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
