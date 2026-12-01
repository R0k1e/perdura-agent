"""Context Agent settings retain the shared writer restrictions and resets."""

from perdura.abi.execution.context import (
    ExecutionContextSettingsPatch,
    ExecutionSettingField,
)
from perdura.abi.execution.settings_fields import SETTINGS_FIELDS
from perdura.app.context_agent_settings import agent_settings_patch


def test_agent_context_settings_explicit_reset_releases_only_requested_field() -> None:
    settings, fields = agent_settings_patch(
        ExecutionContextSettingsPatch(
            user_timezone="Asia/Singapore",
            reset_fields=(ExecutionSettingField.DEFAULT_MODEL_ID,),
        )
    )
    assert fields == ("default_model_id", "user_timezone")
    assert settings.default_model_id is None
    assert settings.user_timezone == "Asia/Singapore"


def test_sandbox_approval_network_and_interaction_are_not_agent_settings() -> None:
    """Those inputs are operator-owned and are not names on the context patch.

    evidence change: access_level and sandbox_mode are no longer
    ExecutionSettingField members, so a reset of them cannot be asked.
    """

    operator = {"sandbox", "approval", "network", "interaction_mode"}
    for field in SETTINGS_FIELDS:
        if field.name in operator:
            assert not field.agent_writable
    assert operator.isdisjoint(ExecutionContextSettingsPatch.model_fields)
