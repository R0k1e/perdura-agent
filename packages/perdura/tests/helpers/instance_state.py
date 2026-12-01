from __future__ import annotations

from perdura.kernel.actor.state import InstanceState
from perdura.kernel.instance.settings_models import InstanceSettingsState

from helpers.host_environment import TEST_HOST_DEFAULTS


def build_empty_instance_settings() -> InstanceSettingsState:
    """Build an explicit test Instance settings seed.

    Carries the same host default recovery fills in, so a state written by a
    test and the state recovered from it are the same state. Leaving it out
    would make every restart test fail on a field neither the test nor the
    runtime chose.
    """

    return InstanceSettingsState(user_timezone=TEST_HOST_DEFAULTS.timezone_name)


def build_empty_instance_state() -> InstanceState:
    """Build an explicit empty Instance state for tests."""

    return InstanceState(settings=build_empty_instance_settings())


__all__ = [
    "build_empty_instance_settings",
    "build_empty_instance_state",
]
