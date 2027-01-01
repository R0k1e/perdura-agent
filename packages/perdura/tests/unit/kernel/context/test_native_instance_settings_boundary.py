"""Fresh native settings do not accept a retired decode-only control."""

import pytest
from perdura.kernel.instance.settings_models import (
    InstanceSettingField,
    InstanceSettingsState,
)
from pydantic import ValidationError


@pytest.mark.parametrize("value", (False, True))
def test_native_instance_state_refuses_the_retired_replay_setting(value: bool) -> None:
    with pytest.raises(ValidationError):
        InstanceSettingsState.model_validate({"replay_retained_calls": value})


def test_retired_replay_control_is_not_a_native_setting_identity() -> None:
    with pytest.raises(ValueError):
        InstanceSettingField("replay_retained_calls")
