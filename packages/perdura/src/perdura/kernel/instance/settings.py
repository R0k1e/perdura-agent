"""Pure decisions and reducers for instance settings Messages."""

from __future__ import annotations

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
    revalidate_replaced_nodes,
)
from perdura.abi.notice.message_name import MessageName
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
    OccurredAt,
    RuntimeComponentId,
    SecretName,
)
from pydantic import TypeAdapter

_MODEL_DEFINITION = TypeAdapter(InstanceModelSettings)


def _binding_index(
    state: InstanceSettingsState,
) -> dict[SecretName, InstanceSecretBinding]:
    return {binding.name: binding for binding in state.secret_bindings}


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

    The deadline is bootstrap configuration. Sandbox, approval and network
    use the instance value when that field is explicit, otherwise the config
    default the caller passes. A field nobody stated has no origin.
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


def _state_with_bindings(
    state: InstanceSettingsState,
    bindings: dict[SecretName, InstanceSecretBinding],
) -> InstanceSettingsState:
    ordered_bindings = tuple(bindings[name] for name in sorted(bindings))
    return revalidate_replaced_nodes(
        state.model_copy(update={"secret_bindings": ordered_bindings}),
        previous=state,
        model_type=InstanceSettingsState,
        location="instance.settings.secret_bindings",
    )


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


def decide_instance_settings_change(
    change: ChangeInstanceSettings,
    state: InstanceSettingsState,
) -> InstanceSettingsChanged:
    """Validate a settings patch against the resulting complete state."""

    apply_instance_settings_patch(state, change.patch, message_id=change.message_id)
    return InstanceSettingsChanged(patch=change.patch)


def decide_always_allow_change(
    change: ChangeAlwaysAllow,
    state: InstanceSettingsState,
) -> InstanceSettingsChanged:
    """State the whole list that results from the entries held now."""

    kept = tuple(entry for entry in state.always_allow if entry not in change.remove)
    return InstanceSettingsChanged(
        patch=InstanceSettingsPatch(
            always_allow=tuple(dict.fromkeys((*kept, *change.add)))
        )
    )


def decide_instance_secret_binding_set(
    change: SetInstanceSecretBinding,
    state: InstanceSettingsState,
) -> InstanceSecretBindingSet:
    """Produce an opaque revision fact; an equal revision is an idempotent set."""

    existing = _binding_index(state).get(change.name)
    if existing is not None and existing.binding_identity != change.binding_identity:
        raise ValueError("Rotating an Instance secret must retain its binding identity")
    return InstanceSecretBindingSet(
        name=change.name,
        revision=change.secret_revision,
        binding_identity=change.binding_identity,
    )


def decide_instance_secret_binding_removal(
    change: RemoveInstanceSecretBinding,
    state: InstanceSettingsState,
) -> InstanceSecretBindingRemoved:
    """Allow removal only while the named binding exists."""

    if change.name not in _binding_index(state):
        raise ValueError(
            "decide_instance_secret_binding_removal: binding does not exist; "
            f"name={change.name!r}"
        )
    return InstanceSecretBindingRemoved(name=change.name)


def reduce_instance_settings_changed(
    state: InstanceSettingsState,
    payload: InstanceSettingsChanged,
    *,
    message_id: MessageId | None = None,
) -> InstanceSettingsState:
    return apply_instance_settings_patch(state, payload.patch, message_id=message_id)


def reduce_instance_secret_binding_set(
    state: InstanceSettingsState,
    payload: InstanceSecretBindingSet,
) -> InstanceSettingsState:
    bindings = _binding_index(state)
    existing = bindings.get(payload.name)
    if existing is not None and existing.binding_identity != payload.binding_identity:
        raise ValueError(
            "An Instance secret rotation cannot replace its binding lifetime"
        )
    binding = InstanceSecretBinding(
        name=payload.name,
        revision=payload.revision,
        binding_identity=payload.binding_identity,
    )
    if existing == binding:
        return state
    next_bindings = {**bindings, payload.name: binding}
    return _state_with_bindings(state, next_bindings)


def reduce_instance_secret_binding_removed(
    state: InstanceSettingsState,
    payload: InstanceSecretBindingRemoved,
) -> InstanceSettingsState:
    bindings = _binding_index(state)
    if payload.name not in bindings:
        raise ValueError(
            "reduce_instance_secret_binding_removed: binding does not exist; "
            f"name={payload.name!r}"
        )
    next_bindings = {
        name: revision for name, revision in bindings.items() if name != payload.name
    }
    return _state_with_bindings(state, next_bindings)


def _message_meta(
    *,
    message_id: MessageId,
    name: MessageName,
    occurred_at: OccurredAt,
    caused_by: MessageId | None,
) -> MessageMeta:
    return MessageMeta(
        id=message_id,
        name=name,
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            content_authority=MessageAuthority.RUNTIME,
            component_id=RuntimeComponentId("actor:backend"),
        ),
        at=occurred_at,
        caused_by=caused_by,
    )


def build_instance_settings_changed_message(
    change: ChangeInstanceSettings | ChangeAlwaysAllow,
    payload: InstanceSettingsChanged,
) -> Message:
    return Message(
        meta=_message_meta(
            message_id=change.message_id,
            name=INSTANCE_SETTINGS_CHANGED_NAME,
            occurred_at=change.occurred_at,
            caused_by=change.caused_by,
        ),
        data=payload,
    )


def build_instance_secret_binding_set_message(
    change: SetInstanceSecretBinding,
    payload: InstanceSecretBindingSet,
) -> Message:
    return Message(
        meta=_message_meta(
            message_id=change.message_id,
            name=INSTANCE_SECRET_BINDING_SET_NAME,
            occurred_at=change.occurred_at,
            caused_by=change.caused_by,
        ),
        data=payload,
    )


def build_instance_secret_binding_removed_message(
    change: RemoveInstanceSecretBinding,
    payload: InstanceSecretBindingRemoved,
) -> Message:
    return Message(
        meta=_message_meta(
            message_id=change.message_id,
            name=INSTANCE_SECRET_BINDING_REMOVED_NAME,
            occurred_at=change.occurred_at,
            caused_by=change.caused_by,
        ),
        data=payload,
    )


__all__ = [
    "apply_instance_settings_patch",
    "build_instance_secret_binding_removed_message",
    "build_instance_secret_binding_set_message",
    "build_instance_settings_changed_message",
    "decide_instance_secret_binding_removal",
    "decide_instance_secret_binding_set",
    "decide_instance_settings_change",
    "instance_execution_settings",
    "instance_execution_settings_with_origin",
    "reduce_instance_secret_binding_removed",
    "reduce_instance_secret_binding_set",
    "reduce_instance_settings_changed",
]
