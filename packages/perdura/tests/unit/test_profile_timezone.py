"""Behavior: an IANA timezone name resolves to its zone; an empty one is UTC."""

from __future__ import annotations

from datetime import UTC
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.temporal import resolve_timezone

_VALID_ZONES = ["Asia/Shanghai", "America/New_York", "Europe/London", "UTC"]


@given(st.sampled_from(_VALID_ZONES))
def test_resolve_timezone_valid_returns_zoneinfo(name: str) -> None:
    assert resolve_timezone(name) == ZoneInfo(name)


@given(st.sampled_from(["Not/AZone", "garbage", "Mars/Phobos"]))
def test_resolve_timezone_invalid_is_rejected(name: str) -> None:
    with pytest.raises(ValueError, match="unknown IANA timezone"):
        resolve_timezone(name)


@pytest.mark.parametrize("name", [None, "", "   "])
def test_resolve_timezone_unspecified_uses_utc(name: str | None) -> None:
    assert resolve_timezone(name) == UTC
