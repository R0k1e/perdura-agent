from __future__ import annotations

from perdura.kernel.instance.rows import InstanceRows
from perdura.kernel.instance.settings_models import InstanceSettingsState

from helpers.host_environment import TEST_HOST_DEFAULTS
from helpers.instance_rows import instance_rows


def build_empty_instance_settings() -> InstanceSettingsState:
    """Build an explicit test Instance settings seed.

    Carries the same host default recovery fills in, so a state written by a
    test and the state recovered from it are the same state. Leaving it out
    would make every restart test fail on a field neither the test nor the
    runtime chose.
    """

    return InstanceSettingsState(user_timezone=TEST_HOST_DEFAULTS.timezone_name)


def build_empty_instance_state() -> InstanceRows:
    """Build an explicit empty Instance state for tests."""

    return instance_rows(settings=build_empty_instance_settings())


__all__ = [
    "build_empty_instance_settings",
    "build_empty_instance_state",
]
