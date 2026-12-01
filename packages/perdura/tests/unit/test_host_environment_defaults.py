"""Behavior: the host contributes its timezone as a built-in default.

An instance nobody has configured still runs somewhere. Discovering its zone
from the host is the only way the value the operator is shown can be the value
the agent uses; before this the runtime silently used UTC while the dashboard
promised the host zone in two separate strings.

The properties asserted here are the ones a caller depends on regardless of
which host runs the suite: a resolvable answer always, without raising.
"""

from __future__ import annotations

import pytest
from perdura.abi.temporal import resolve_timezone
from perdura.app.config.host_environment_defaults import (
    host_timezone_name,
    timezone_name_from_host,
)


def test_host_timezone_is_always_a_zone_the_runtime_can_resolve() -> None:
    """Whatever this host is, the answer feeds resolve_timezone without raising."""
    discovered = host_timezone_name()

    assert isinstance(discovered, str)
    assert discovered != ""
    assert resolve_timezone(discovered) is not None


@pytest.mark.parametrize(
    ("declared", "expected"),
    [
        ("Asia/Shanghai", "Asia/Shanghai"),
        ("  Europe/London  ", "Europe/London"),
        # A host that names no zone, or names one this build has no data for,
        # is a host running in UTC rather than a startup failure.
        (None, "UTC"),
        ("", "UTC"),
        ("Mars/Phobos", "UTC"),
    ],
)
def test_declared_zone_is_taken_only_when_it_resolves(
    declared: str | None,
    expected: str,
) -> None:
    assert timezone_name_from_host(declared) == expected
