"""Host inference resolves credentials; Step selection retains binding identity."""

from __future__ import annotations

import pytest
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.security import SecretBindingMetadata, SecretNotBoundError
from perdura.infra.runtime.inference.registry import selected_provider_model_metadata
from perdura.kernel.instance.settings import (
    build_instance_settings_changed_message,
    decide_instance_settings_change,
    reduce_instance_settings_changed,
)
from perdura.kernel.instance.settings_models import (
    ChangeInstanceSettings,
    InstanceModelSettings,
    InstanceSecretBinding,
    InstanceSettingsChanged,
    InstanceSettingsPatch,
    InstanceSettingsState,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    SecretBindingId,
    SecretName,
    SecretRevision,
)

_KEY_NAME = "PRIMARY_PROVIDER_KEY"  # pragma: allowlist secret


def _instance_model_settings() -> InstanceSettingsState:
    before = InstanceSettingsState(
        secret_bindings=(
            InstanceSecretBinding(
                name=SecretName(_KEY_NAME),
                binding_identity=SecretBindingId("selected-key-lifetime"),
                revision=SecretRevision("selected-key-revision"),
            ),
        )
    )
    change = ChangeInstanceSettings(
        patch=InstanceSettingsPatch(
            default_model_id="selected",
            models=(
                InstanceModelSettings(
                    model_id="selected",
                    model_name="selected-model",
                    protocol="responses",
                    api_key_ref=SecretName(_KEY_NAME),
                ),
                InstanceModelSettings(
                    model_id="unselected",
                    model_name="unselected-model",
                    protocol="openai",
                    api_key_ref=SecretName("UNBOUND_OTHER_KEY"),
                ),
                InstanceModelSettings(
                    model_id="subscription",
                    model_name="subscription-model",
                    protocol="openai-codex",
                ),
            ),
        ),
        message_id=MessageId("configured-model-definitions"),
        occurred_at=OccurredAt(1),
        caused_by=None,
    )
    message = build_instance_settings_changed_message(
        change, decide_instance_settings_change(change, before)
    )
    assert isinstance(message.data, InstanceSettingsChanged)
    return reduce_instance_settings_changed(
        before, message.data, message_id=message.meta.id
    )


def test_step_selection_uses_the_actual_binding_and_ignores_other_model_credentials() -> (
    None
):
    selected = selected_provider_model_metadata(_instance_model_settings(), "selected")

    assert selected is not None
    assert selected.owner == IMProfileOwner.instance()
    assert selected.api_key_binding == SecretBindingMetadata(
        name=SecretName(_KEY_NAME),
        owner=IMProfileOwner.instance(),
        binding_identity=SecretBindingId("selected-key-lifetime"),
    )


def test_replacing_a_model_key_binding_does_not_reuse_its_previous_lifetime() -> None:
    before = _instance_model_settings()
    selected_before = selected_provider_model_metadata(before, "selected")
    after = before.model_copy(
        update={
            "secret_bindings": (
                InstanceSecretBinding(
                    name=SecretName(_KEY_NAME),
                    binding_identity=SecretBindingId("replacement-key-lifetime"),
                    revision=SecretRevision("replacement-key-revision"),
                ),
            )
        }
    )
    selected_after = selected_provider_model_metadata(after, "selected")

    assert selected_before is not None
    assert selected_after is not None
    assert selected_before.api_key_binding is not None
    assert selected_after.api_key_binding is not None
    assert selected_before.api_key_binding.binding_identity == "selected-key-lifetime"
    assert selected_after.api_key_binding.binding_identity == "replacement-key-lifetime"


def test_step_selection_refuses_an_unbound_selected_credential() -> None:
    with pytest.raises(SecretNotBoundError):
        selected_provider_model_metadata(_instance_model_settings(), "unselected")


def test_a_subscription_without_a_key_reference_retains_its_selected_route() -> None:
    selected = selected_provider_model_metadata(
        _instance_model_settings(), "subscription"
    )

    assert selected is not None
    assert selected.model_id == "subscription"
    assert selected.configuration.provider == "openai-codex"
    assert selected.api_key_binding is None
