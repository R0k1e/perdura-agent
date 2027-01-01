"""Capture configuration is committed Instance administration."""

import pytest
from perdura.abi.execution.context import ExecutionContextSettingsPatch
from perdura.abi.execution.settings_fields import SETTINGS_FIELDS
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.app.config.scoped_settings import (
    instance_settings_scoped_patch_from_fields,
)
from perdura.app.config.scoped_settings_document import (
    ScopedSettingsPatchRejected,
    require_patch_scope_support,
)
from perdura.kernel.instance.settings import apply_instance_settings_patch
from perdura.kernel.instance.settings_models import (
    InstanceSettingField,
    InstanceSettingsPatch,
    InstanceSettingsState,
)


def test_native_capture_values_and_reset_use_instance_defaults() -> None:
    configured = apply_instance_settings_patch(
        InstanceSettingsState(),
        InstanceSettingsPatch(
            trace_enabled=False, retention_max_diagnostics=800, evaluation_preset=True
        ),
    )
    assert (
        configured.trace_enabled,
        configured.retention_max_diagnostics,
        configured.evaluation_preset,
    ) == (False, 800, True)
    reset = apply_instance_settings_patch(
        configured,
        InstanceSettingsPatch(
            reset_fields=(
                InstanceSettingField.TRACE_ENABLED,
                InstanceSettingField.RETENTION_MAX_DIAGNOSTICS,
                InstanceSettingField.EVALUATION_PRESET,
            )
        ),
    )
    assert (
        reset.trace_enabled,
        reset.retention_max_diagnostics,
        reset.evaluation_preset,
    ) == (True, 500, False)


def test_context_cannot_declare_instance_capture_configuration() -> None:
    patch = instance_settings_scoped_patch_from_fields({"trace_enabled": False})
    with pytest.raises(ScopedSettingsPatchRejected):
        require_patch_scope_support(scope=OwnerScopeKind.CONTEXT, patch=patch)
    require_patch_scope_support(scope=OwnerScopeKind.INSTANCE, patch=patch)


@pytest.mark.parametrize(
    "name",
    (
        "trace_enabled",
        "retention_max_traces",
        "retention_max_diagnostics",
        "evaluation_preset",
    ),
)
def test_capture_controls_are_operator_only_and_restart_required(name: str) -> None:
    [field] = [field for field in SETTINGS_FIELDS if field.name == name]
    assert field.stated_at == (OwnerScopeKind.INSTANCE,)
    assert field.agent_write == {}
    assert field.restart_required is True
    with pytest.raises(ValueError):
        ExecutionContextSettingsPatch.model_validate({name: True})


def test_prior_scalar_record_uses_native_defaults_without_rewriting_history() -> None:
    current = InstanceSettingsState().model_dump(exclude={"models", "secret_bindings"})
    prior = {
        key: value
        for key, value in current.items()
        if key
        not in {
            "trace_enabled",
            "retention_max_traces",
            "retention_max_diagnostics",
            "evaluation_preset",
        }
    }
    decoded = InstanceSettingsState.model_validate(prior)
    assert (
        decoded.trace_enabled,
        decoded.retention_max_diagnostics,
        decoded.evaluation_preset,
    ) == (True, 500, False)


def test_a_scalar_record_without_subagents_enabled_admits_the_default() -> None:
    current = InstanceSettingsState().model_dump(exclude={"models", "secret_bindings"})
    prior = {key: value for key, value in current.items() if key != "subagents_enabled"}
    decoded = InstanceSettingsState.model_validate(prior)
    assert decoded.subagents_enabled is True


def test_retention_must_be_positive() -> None:
    with pytest.raises(ValueError):
        instance_settings_scoped_patch_from_fields({"retention_max_diagnostics": 0})
