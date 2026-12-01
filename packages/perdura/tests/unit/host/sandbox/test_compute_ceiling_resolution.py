from __future__ import annotations

import platform

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.infra.runtime.sandbox.patches import resolve_compute_ceilings

_NON_DARWIN_PLATFORM_NAMES = st.sampled_from(["Linux", "FreeBSD", "SunOS", "AIX"])


@given(
    rlimit_as_mb=st.floats(min_value=0, allow_nan=False, allow_infinity=False),
    rlimit_cpu_seconds=st.integers(min_value=0, max_value=2**31 - 1),
)
def test_darwin_always_reports_the_address_space_ceiling_as_not_installed(
    rlimit_as_mb: float,
    rlimit_cpu_seconds: int,
) -> None:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(platform, "system", lambda: "Darwin")
        resolved = resolve_compute_ceilings(
            rlimit_as_mb=rlimit_as_mb,
            rlimit_cpu_seconds=rlimit_cpu_seconds,
        )

    assert resolved.rlimit_as_mb == 0.0
    assert resolved.rlimit_cpu_seconds == rlimit_cpu_seconds


@given(
    platform_name=_NON_DARWIN_PLATFORM_NAMES,
    rlimit_as_mb=st.floats(min_value=0, allow_nan=False, allow_infinity=False),
    rlimit_cpu_seconds=st.integers(min_value=0, max_value=2**31 - 1),
)
def test_non_darwin_platforms_pass_both_ceilings_through_unchanged(
    platform_name: str,
    rlimit_as_mb: float,
    rlimit_cpu_seconds: int,
) -> None:
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(platform, "system", lambda: platform_name)
        resolved = resolve_compute_ceilings(
            rlimit_as_mb=rlimit_as_mb,
            rlimit_cpu_seconds=rlimit_cpu_seconds,
        )

    assert resolved.rlimit_as_mb == rlimit_as_mb
    assert resolved.rlimit_cpu_seconds == rlimit_cpu_seconds
