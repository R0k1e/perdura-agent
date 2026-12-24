"""The Dashboard settings document, projected from the settings declaration."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.settings_fields import (
    OPERATOR_FIELDS,
    SettingsField,
)
from perdura.abi.json import JsonValue
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.provider import (
    ProviderDescriptor,
)
from perdura.app.config.derive import project_model_settings_view
from perdura.app.config.owner_scoped_secrets import ScopedSecretFieldState
from perdura.app.config.paths_settings import read_paths_settings
from perdura.app.config.ports import ConfigStorage
from perdura.app.config.scoped_settings import (
    ScopedSettingsPatch,
)
from perdura.contracts.dashboard.scopes import (
    ConfigValueSource,
    DashboardScopedSettingsDocumentView,
    DashboardScopedSettingsFieldView,
    DashboardSettingsFieldKey,
    DashboardSettingsGroupId,
    DashboardSettingsGroupKind,
    DashboardSettingsGroupView,
    DashboardSettingsSurfaceId,
    DashboardSettingsSurfaceView,
)
from perdura.contracts.dashboard.settings import ProviderOptionsCatalogView
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.instance.settings_models import InstanceSettingsState
from perdura.primitive.identities import ContextId, InferenceAddress


class ScopedSettingsPatchRejected(ValueError):
    """A ScopedSettingsPatch declares a field its target scope does not support."""


class SettingsConfig(Protocol):
    @property
    def storage(self) -> ConfigStorage: ...

    def provider_options_catalog(self) -> ProviderOptionsCatalogView: ...


@dataclass(frozen=True)
class _Entry:
    """One document entry: a declared setting, or a fact shown beside them."""

    key: DashboardSettingsFieldKey
    group: str
    control_kind: str
    scopes: tuple[OwnerScopeKind, ...]
    setting: SettingsField | None = None

    @property
    def section(self) -> str:
        return self.key.value.partition(".")[0]

    @property
    def name(self) -> str:
        return self.key.value.partition(".")[2]


_OPERATOR_FIELD_BY_NAME = {field.name: field for field in OPERATOR_FIELDS}


def _entry(key: DashboardSettingsFieldKey) -> _Entry:
    if key is DashboardSettingsFieldKey.SECRETS_LOCATORS:
        return _Entry(
            key,
            DashboardSettingsGroupId.STORED_CREDENTIALS,
            "secret_locators",
            (OwnerScopeKind.INSTANCE, OwnerScopeKind.CONTEXT),
        )
    field = _OPERATOR_FIELD_BY_NAME.get(key.value.partition(".")[2])
    if field is None or field.group is None:
        return _Entry(
            key,
            DashboardSettingsGroupId.SYSTEM_PATHS,
            "path",
            (OwnerScopeKind.INSTANCE,),
        )
    return _Entry(
        key, field.group.id, field.control_kind, field.settings_plane_scopes, field
    )


_ENTRIES: tuple[_Entry, ...] = tuple(_entry(key) for key in DashboardSettingsFieldKey)
_ENTRY_BY_NAME: Mapping[str, _Entry] = {entry.name: entry for entry in _ENTRIES}

_S = DashboardSettingsSurfaceId
_G = DashboardSettingsGroupId
_CONTEXT_SURFACES = (
    (_S.GENERAL, (_G.PROFILE,)),
    (_S.MODELS, (_G.DEFAULT_MODEL,)),
    (_S.SECRETS, (_G.ADD_CREDENTIAL, _G.STORED_CREDENTIALS)),
    (_S.EXECUTION, (_G.CONTEXT,)),
)
_INSTANCE_SURFACES = (
    (
        _S.GENERAL,
        (
            _G.PROFILE,
            _G.NOTIFICATION_PREFERENCES,
            _G.PRODUCT_UPDATES,
            _G.SETUP_ENTRY,
        ),
    ),
    (_S.PERMISSIONS, (_G.POLICY,)),
    (_S.CONNECTION, (_G.CONNECTIONS,)),
    (_S.EXECUTION, (_G.INFERENCE, _G.CONTEXT, _G.SUBAGENTS)),
    (_S.MODELS, (_G.DEFAULT_MODEL, _G.MODEL_REGISTRY)),
    (_S.SECRETS, (_G.ADD_CREDENTIAL, _G.STORED_CREDENTIALS)),
    (_S.DIAGNOSTICS, (_G.DIAGNOSTICS_CAPTURE, _G.SYSTEM_PATHS)),
)
_OWN_KINDS = frozenset(kind.value for kind in DashboardSettingsGroupKind)


def _group(
    group: DashboardSettingsGroupId, scope: OwnerScopeKind
) -> DashboardSettingsGroupView:
    # A Context shows every execution setting it may state in one group.
    whole_section = scope is OwnerScopeKind.CONTEXT and group is _G.CONTEXT
    return DashboardSettingsGroupView(
        id=group,
        kind=DashboardSettingsGroupKind(group.value)
        if group.value in _OWN_KINDS
        else DashboardSettingsGroupKind.SCOPED_FIELDS,
        field_keys=tuple(
            entry.key
            for entry in _ENTRIES
            if scope in entry.scopes
            and (
                entry.section == "execution" if whole_section else entry.group == group
            )
        ),
    )


def _surfaces(scope: OwnerScopeKind) -> tuple[DashboardSettingsSurfaceView, ...]:
    return tuple(
        DashboardSettingsSurfaceView(
            id=surface, groups=tuple(_group(group, scope) for group in groups)
        )
        for surface, groups in (
            _INSTANCE_SURFACES
            if scope is OwnerScopeKind.INSTANCE
            else _CONTEXT_SURFACES
        )
    )


def require_patch_scope_support(
    *,
    scope: OwnerScopeKind,
    patch: ScopedSettingsPatch,
) -> None:
    unsupported = sorted(
        entry.key.value
        for name in patch.stated()
        if scope not in (entry := _ENTRY_BY_NAME[name]).scopes
    )
    if patch.revoke_always_allow and scope is not OwnerScopeKind.INSTANCE:
        unsupported.append("revoke_always_allow")
    if unsupported:
        raise ScopedSettingsPatchRejected(
            f"Scoped settings patch declares unsupported field(s) for {scope.value}: "
            f"{', '.join(unsupported)}"
        )


def _metadata(
    entry: _Entry,
    *,
    scope: OwnerScopeKind,
    provider_options_catalog: ProviderOptionsCatalogView,
    instance_model_ids: tuple[str, ...],
) -> JsonValue | None:
    if (
        scope is OwnerScopeKind.INSTANCE
        and entry.setting is not None
        and entry.setting.restart_required
    ):
        return {"restart_required": True}
    if entry.name == "default_model_id":
        return {"available_model_ids": list(instance_model_ids)}
    if entry.name == "models":
        return {
            "protocol_details": [
                _provider_descriptor_metadata(descriptor)
                for descriptor in provider_options_catalog.protocol_details
            ]
        }
    return None


def _provider_descriptor_metadata(descriptor: ProviderDescriptor) -> JsonValue:
    return {
        "name": descriptor.name,
        "auth_mode": descriptor.auth_mode.value,
        "default_api_base_url": descriptor.default_api_base_url,
        "auth_label": descriptor.auth_label,
        "auth_copy": descriptor.auth_copy,
        "requires_api_key": descriptor.requires_api_key,
        "accepts_auth_file": descriptor.accepts_auth_file,
        "account_usage_access_mode": descriptor.account_usage_access_mode.value,
        "supports_custom_base_url": descriptor.supports_custom_base_url,
        "auth_file_path": descriptor.auth_file_path,
        "login_status": descriptor.login_status.value,
    }


def _setting_view(
    entry: _Entry,
    *,
    editable: bool,
    metadata: JsonValue | None,
    local_value: JsonValue | None,
    effective_value: JsonValue | None,
    inherited_from: ConfigValueSource,
    configuration: ResolvedContext | None = None,
) -> DashboardScopedSettingsFieldView:
    prerequisite = None if entry.setting is None else entry.setting.depends_on
    return DashboardScopedSettingsFieldView(
        key=entry.key,
        section=entry.section,
        control_kind=entry.control_kind,
        editable=editable,
        secret=False,
        supported_scopes=entry.scopes,
        metadata=metadata,
        depends_on=None if prerequisite is None else _ENTRY_BY_NAME[prerequisite].key,
        local_value=local_value,
        effective_value=effective_value,
        inherited_from=inherited_from,
        origin=None if configuration is None else configuration.origin_for(entry.name),
    )


def _secret_view(
    entry: _Entry, state: ScopedSecretFieldState
) -> DashboardScopedSettingsFieldView:
    return DashboardScopedSettingsFieldView(
        key=entry.key,
        section=entry.section,
        control_kind=entry.control_kind,
        editable=False,
        secret=True,
        supported_scopes=entry.scopes,
        metadata=state.metadata,
        local_value=[item.model_dump(mode="json") for item in state.local_locators],
        effective_value=[
            item.model_dump(mode="json") for item in state.effective_locators
        ],
        inherited_from=state.inherited_from,
    )


def build_context_settings_document(
    *,
    configuration: ResolvedContext,
    context_id: ContextId,
    inference_id: InferenceAddress | None,
    read_only: bool,
    provider_options_catalog: ProviderOptionsCatalogView,
    instance_model_ids: tuple[str, ...],
    secret_field_state: ScopedSecretFieldState,
) -> DashboardScopedSettingsDocumentView:
    """Project native provenance through the declared settings."""
    leaf = configuration.lineage[-1]
    if leaf.context_id != context_id:
        raise ValueError("Settings configuration belongs to another Context")
    effective = configuration.settings.model_dump(mode="json")

    def view(entry: _Entry) -> DashboardScopedSettingsFieldView:
        if entry.setting is None:
            return _secret_view(entry, secret_field_state)
        value = effective[entry.name]
        scope = configuration.scope_for(entry.name)
        return _setting_view(
            entry,
            editable=not read_only,
            metadata=_metadata(
                entry,
                scope=OwnerScopeKind.CONTEXT,
                provider_options_catalog=provider_options_catalog,
                instance_model_ids=instance_model_ids,
            ),
            local_value=value if configuration.origin_for(entry.name) == leaf else None,
            effective_value=value,
            inherited_from=ConfigValueSource.BUILTIN
            if scope is None
            else ConfigValueSource(scope.value),
            configuration=configuration,
        )

    return DashboardScopedSettingsDocumentView(
        scope=OwnerScopeKind.CONTEXT,
        context_id=context_id,
        inference_id=inference_id,
        revision=leaf.revision,
        lineage=configuration.lineage,
        read_only=read_only,
        surfaces=_surfaces(OwnerScopeKind.CONTEXT),
        fields=tuple(
            view(entry) for entry in _ENTRIES if OwnerScopeKind.CONTEXT in entry.scopes
        ),
    )


def build_instance_settings_document(
    *,
    config_service: SettingsConfig,
    instance_settings: InstanceSettingsState,
    secret_field_state: ScopedSecretFieldState,
) -> DashboardScopedSettingsDocumentView:
    """Instance administration uses its own explicit values and the same controls."""
    models = project_model_settings_view(instance_settings).models
    values: dict[str, JsonValue] = {
        **instance_settings.model_dump(mode="json"),
        **read_paths_settings(config_service.storage).model_dump(mode="json"),
        "models": [model.model_dump(mode="json") for model in models],
    }
    explicit = {field.value for field in instance_settings.explicit_fields}

    def view(entry: _Entry) -> DashboardScopedSettingsFieldView:
        if entry.key is DashboardSettingsFieldKey.SECRETS_LOCATORS:
            return _secret_view(entry, secret_field_state)
        stated = entry.name in explicit
        return _setting_view(
            entry,
            editable=entry.setting is not None,
            metadata=_metadata(
                entry,
                scope=OwnerScopeKind.INSTANCE,
                provider_options_catalog=config_service.provider_options_catalog(),
                instance_model_ids=tuple(str(model.model_id) for model in models),
            ),
            local_value=values[entry.name] if stated else None,
            effective_value=values[entry.name],
            inherited_from=ConfigValueSource.INSTANCE
            if stated
            else ConfigValueSource.BUILTIN,
        )

    return DashboardScopedSettingsDocumentView(
        scope=OwnerScopeKind.INSTANCE,
        surfaces=_surfaces(OwnerScopeKind.INSTANCE),
        fields=tuple(
            view(entry) for entry in _ENTRIES if OwnerScopeKind.INSTANCE in entry.scopes
        ),
    )


def context_settings_intent(
    patch: ScopedSettingsPatch,
) -> tuple[ExecutionSettings, tuple[str, ...]]:
    """Translate the operator's patch into explicitly selected typed declarations."""
    require_patch_scope_support(scope=OwnerScopeKind.CONTEXT, patch=patch)
    values = patch.stated()
    if not values:
        raise ScopedSettingsPatchRejected("Context settings patch has no declarations")
    return ExecutionSettings.model_validate(values), tuple(sorted(values))


__all__ = [
    "ScopedSettingsPatchRejected",
    "SettingsConfig",
    "build_context_settings_document",
    "build_instance_settings_document",
    "context_settings_intent",
    "require_patch_scope_support",
]
