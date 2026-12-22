"""A settlement budget that cannot fund a single append is refused."""

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.kernel.config import ExecutionConfig


@given(
    settlement_timeout_seconds=st.one_of(
        st.floats(max_value=0.0), st.just(float("inf")), st.just(float("nan"))
    )
)
def test_a_settlement_budget_that_cannot_fund_an_append_is_refused(
    settlement_timeout_seconds: float,
) -> None:
    with pytest.raises(ValueError, match="settlement_timeout_seconds"):
        ExecutionConfig(
            runtime_operation_timeout_seconds=2,
            settlement_timeout_seconds=settlement_timeout_seconds,
        )
