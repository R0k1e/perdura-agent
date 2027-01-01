"""Pure decisions and reducers for instance settings Messages."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from perdura.kernel.instance.rows import InstanceTransaction

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.notice.message import (
    revalidate_replaced_nodes,
)
from perdura.abi.plugin.ownership import OwnerScopeKind, PluginBinding
from perdura.kernel.instance.plugins import InstancePluginConfiguration
from perdura.kernel.instance.settings_models import (
    HOST_SUPPLIED_SETTING_FIELDS,
    INSTANCE_SECRET_BINDING_REMOVED_NAME,
    INSTANCE_SECRET_BINDING_SET_NAME,
    INSTANCE_SETTINGS_CHANGED_NAME,
    ChangeAlwaysAllow,
    ChangeInstanceSettings,
    InstanceModelRecord,
    InstanceModelSettings,
    InstanceSecretBinding,
    InstanceSecretBindingRemoved,
    InstanceSecretBindingSet,
    InstanceSettingField,
    InstanceSettingsChanged,
    InstanceSettingsPatch,
    InstanceSettingsState,
    RemoveInstanceSecretBinding,
    ResolvedSettings,
    SetInstanceSecretBinding,
)
from perdura.primitive.identities import (
    MessageId,
)
from pydantic import TypeAdapter

_MODEL_DEFINITION = TypeAdapter(InstanceModelSettings)


_INSTANCE_STATED_EXECUTION_FIELDS: tuple[InstanceSettingField, ...] = (
    InstanceSettingField.DEFAULT_MODEL_ID,
    InstanceSettingField.USER_TIMEZONE,
    InstanceSettingField.SANDBOX,
    InstanceSettingField.APPROVAL,
    InstanceSettingField.NETWORK,
    InstanceSettingField.SUBAGENTS_ENABLED,
)


def instance_execution_settings_with_origin(
    state: InstanceSettingsState,
    *,
    code_program_timeout_seconds: float | None = None,
    sandbox: SandboxMode | None = None,
    approval: ApprovalPolicy | None = None,
    network: bool | None = None,
    plugin_configurations: tuple[InstancePluginConfiguration, ...] = (),
    core_bindings: tuple[PluginBinding, ...] = (),
) -> ResolvedSettings:
    """Project the Instance-owned execution fields, each with what states it.

    The Host supplies its runtime operation timeout from bootstrap configuration.
    Sandbox, approval and network use the instance value when that field is
    explicit, otherwise the config default the caller passes. A field nobody
    stated has no origin.
    """

    explicit = set(state.explicit_fields)
    values = ExecutionSettings(
        default_model_id=state.default_model_id,
        user_timezone=state.user_timezone,
        sandbox=state.sandbox if InstanceSettingField.SANDBOX in explicit else sandbox,
        approval=(
            state.approval if InstanceSettingField.APPROVAL in explicit else approval
        ),
        network=state.network if InstanceSettingField.NETWORK in explicit else network,
        subagents_enabled=state.subagents_enabled,
        code_program_timeout_seconds=code_program_timeout_seconds,
        interaction_mode=RunInteractionMode.INTERACTIVE,
    )
    origin: dict[str, OwnerScopeKind | None] = {
        field.value: (OwnerScopeKind.INSTANCE if field in explicit else None)
        for field in _INSTANCE_STATED_EXECUTION_FIELDS
    }
    origin["code_program_timeout_seconds"] = (
        None if code_program_timeout_seconds is None else OwnerScopeKind.INSTANCE
    )
    return ResolvedSettings(
        values=values,
        origin=origin,
        plugin_configurations=plugin_configurations,
        core_bindings=core_bindings,
    )


def instance_execution_settings(
    state: InstanceSettingsState,
    *,
    code_program_timeout_seconds: float | None = None,
    sandbox: SandboxMode | None = None,
    approval: ApprovalPolicy | None = None,
    network: bool | None = None,
) -> ExecutionSettings:
    """The Instance-owned execution fields a Job and its Tasks inherit."""

    return instance_execution_settings_with_origin(
        state,
        code_program_timeout_seconds=code_program_timeout_seconds,
        sandbox=sandbox,
        approval=approval,
        network=network,
    ).values


def apply_instance_settings_patch(
    state: InstanceSettingsState,
    patch: InstanceSettingsPatch,
    *,
    message_id: MessageId | None = None,
) -> InstanceSettingsState:
    """Apply the explicitly set or reset fields to the current settings."""

    patch_data = {
        name: value
        for name in InstanceSettingsPatch.model_fields
        if name not in {"reset_fields", "models"}
        and (value := getattr(patch, name)) is not None
    }
    if patch.models is not None:
        previous = {model.model_id: model for model in state.models}
        records: list[InstanceModelRecord] = []
        for definition in patch.models:
            payload = _MODEL_DEFINITION.dump_python(definition, mode="python")
            existing = previous.get(definition.model_id)
            if (
                existing is not None
                and _MODEL_DEFINITION.dump_python(existing, mode="python") == payload
            ):
                records.append(existing)
                continue
            if message_id is None:
                raise ValueError("A model definition requires its actual native fact")
            records.append(
                InstanceModelRecord.model_validate(
                    {**payload, "definition_message_id": message_id}
                )
            )
        patch_data["models"] = tuple(records)
    reset_fields = frozenset(patch.reset_fields)
    for field in reset_fields & HOST_SUPPLIED_SETTING_FIELDS:
        patch_data[field.value] = None
    notification_defaults = {
        InstanceSettingField.INTERACTION_POPUP_ENABLED: True,
        InstanceSettingField.INTERACTION_SOUND_ENABLED: False,
    }
    for field in reset_fields & notification_defaults.keys():
        patch_data[field.value] = notification_defaults[field]
    defaults = InstanceSettingsState()
    for field in reset_fields:
        if field.value in {
            "trace_enabled",
            "retention_max_traces",
            "retention_max_diagnostics",
            "evaluation_preset",
            "sandbox",
            "approval",
            "network",
            "subagents_enabled",
        }:
            patch_data[field.value] = getattr(defaults, field.value)
    if InstanceSettingField.SANDBOX in reset_fields:
        patch_data[InstanceSettingField.SANDBOX.value] = SandboxMode.WORKSPACE_WRITE
    if InstanceSettingField.APPROVAL in reset_fields:
        patch_data[InstanceSettingField.APPROVAL.value] = ApprovalPolicy.ON_REQUEST
    if InstanceSettingField.NETWORK in reset_fields:
        patch_data[InstanceSettingField.NETWORK.value] = True
    explicit_fields = {
        *(field for field in state.explicit_fields if field not in reset_fields),
        *(
            InstanceSettingField(field_name)
            for field_name in patch.model_fields_set
            if field_name in InstanceSettingField
            if getattr(patch, field_name) is not None
        ),
    }
    stated_fields = tuple(sorted(explicit_fields, key=lambda item: item.value))
    if stated_fields != state.explicit_fields:
        patch_data["explicit_fields"] = stated_fields
    return revalidate_replaced_nodes(
        state.model_copy(update=patch_data),
        previous=state,
        model_type=InstanceSettingsState,
        location="instance.settings.patch",
    )


def change_instance_settings(
    tx: InstanceTransaction, data: ChangeInstanceSettings
) -> None:
    _apply_settings_patch(
        tx, data.patch, message_id=data.message_id, caused_by=data.caused_by
    )


def change_always_allow(tx: InstanceTransaction, data: ChangeAlwaysAllow) -> None:
    """Add and remove single entries; the fact states the whole list that results."""

    held = tx.rows.settings.always_allow
    kept = tuple(entry for entry in held if entry not in data.remove)
    _apply_settings_patch(
        tx,
        InstanceSettingsPatch(always_allow=tuple(dict.fromkeys((*kept, *data.add)))),
        message_id=data.message_id,
        caused_by=data.caused_by,
    )


def _apply_settings_patch(
    tx: InstanceTransaction,
    patch: InstanceSettingsPatch,
    *,
    message_id: MessageId,
    caused_by: MessageId | None,
) -> None:
    tx.put_settings(
        apply_instance_settings_patch(tx.rows.settings, patch, message_id=message_id)
    )
    tx.fact(
        INSTANCE_SETTINGS_CHANGED_NAME,
        InstanceSettingsChanged(patch=patch),
        caused_by=caused_by,
    )


def set_instance_secret_binding(
    tx: InstanceTransaction, data: SetInstanceSecretBinding
) -> None:
    """Bind an opaque revision; setting an equal revision again changes nothing."""

    existing = tx.rows.settings.secret_binding(data.name)
    if existing is not None and existing.binding_identity != data.binding_identity:
        raise ValueError("Rotating an Instance secret must retain its binding identity")
    tx.put(
        InstanceSecretBinding(
            name=data.name,
            revision=data.secret_revision,
            binding_identity=data.binding_identity,
        )
    )
    tx.fact(
        INSTANCE_SECRET_BINDING_SET_NAME,
        InstanceSecretBindingSet(
            name=data.name,
            revision=data.secret_revision,
            binding_identity=data.binding_identity,
        ),
        caused_by=data.caused_by,
    )


def remove_instance_secret_binding(
    tx: InstanceTransaction, data: RemoveInstanceSecretBinding
) -> None:
    binding = tx.rows.settings.secret_binding(data.name)
    if binding is None:
        raise ValueError(f"secret binding does not exist; name={data.name!r}")
    tx.delete(binding)
    tx.fact(
        INSTANCE_SECRET_BINDING_REMOVED_NAME,
        InstanceSecretBindingRemoved(name=data.name),
        caused_by=data.caused_by,
    )


__all__ = [
    "apply_instance_settings_patch",
    "change_always_allow",
    "change_instance_settings",
    "instance_execution_settings",
    "instance_execution_settings_with_origin",
    "remove_instance_secret_binding",
    "set_instance_secret_binding",
]
