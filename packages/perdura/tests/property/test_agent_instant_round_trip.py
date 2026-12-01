"""Every instant an Agent can read is an instant it can write back."""

from __future__ import annotations

from datetime import datetime

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.temporal import admit_instant_epoch_seconds, render_iso_timestamp

_ZONES = (
    None,
    "UTC",
    "Asia/Shanghai",
    "Asia/Kolkata",
    "America/Los_Angeles",
    "Pacific/Chatham",
)


@given(
    epoch_seconds=st.integers(min_value=0, max_value=4_102_444_800),
    zone=st.sampled_from(_ZONES),
)
def test_a_rendered_instant_admits_back_to_the_same_second(
    epoch_seconds: int, zone: str | None
) -> None:
    rendered = render_iso_timestamp(float(epoch_seconds), timezone_name=zone)

    assert admit_instant_epoch_seconds(rendered, parameter="until") == float(
        epoch_seconds
    )
    assert datetime.fromisoformat(rendered).timestamp() == float(epoch_seconds)


@given(
    epoch_seconds=st.integers(min_value=0, max_value=4_102_444_800),
    zone=st.sampled_from(_ZONES),
)
def test_a_rendered_instant_with_its_offset_removed_is_never_admitted(
    epoch_seconds: int, zone: str | None
) -> None:
    rendered = render_iso_timestamp(float(epoch_seconds), timezone_name=zone)
    naive = datetime.fromisoformat(rendered).replace(tzinfo=None).isoformat()

    try:
        admit_instant_epoch_seconds(naive, parameter="until")
    except ValueError as refusal:
        assert "no instant" in str(refusal)
    else:
        raise AssertionError("a naive value was admitted")
