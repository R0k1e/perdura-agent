from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.temporal import AgentVisibleTimestamp, render_iso_timestamp


@given(
    st.floats(
        min_value=0.0,
        max_value=4_000_000_000.0,
        allow_nan=False,
        allow_infinity=False,
        width=64,
    )
)
def test_agent_visible_timestamp_is_one_stable_string_authority(value: float) -> None:
    rendered = render_iso_timestamp(value, timezone_name="UTC")
    assert AgentVisibleTimestamp(rendered) == rendered
    assert isinstance(rendered, str)
