"""Fresh native settings do not accept a retired decode-only control."""

import pytest
from perdura.kernel.actor.instance_state_contracts import (
    INSTANCE_SETTINGS,
    InstanceSettingsScalarRecord,
)
from perdura.kernel.instance.settings_models import (
    InstanceSettingField,
    InstanceSettingsState,
)
from pydantic import ValidationError


@pytest.mark.parametrize("value", (False, True))
def test_native_instance_state_refuses_the_retired_replay_setting(value: bool) -> None:
    with pytest.raises(ValidationError):
        InstanceSettingsState.model_validate({"replay_retained_calls": value})


@pytest.mark.parametrize("value", (False, True))
def test_native_settings_record_decoder_refuses_the_retired_control(
    value: bool,
) -> None:
    fields = frozenset(InstanceSettingsScalarRecord.model_fields)
    payload = InstanceSettingsState().model_dump(mode="json", include=fields)
    payload["replay_retained_calls"] = value
    with pytest.raises(ValidationError):
        INSTANCE_SETTINGS.payload_adapter.validate_python(payload)


def test_retired_replay_control_is_not_a_native_setting_identity() -> None:
    with pytest.raises(ValueError):
        InstanceSettingField("replay_retained_calls")
