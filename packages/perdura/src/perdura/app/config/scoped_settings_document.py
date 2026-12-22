from __future__ import annotations

from dataclasses import dataclass, replace

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.settings_fields import SETTINGS_FIELD_BY_NAME
from perdura.abi.json import JsonValue
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.provider import (
    ProviderDescriptor,
)
from perdura.app.config.derive import project_model_settings_view
from perdura.app.config.owner_scoped_secrets import ScopedSecretFieldState
from perdura.app.config.paths_settings import PathsSettingsView, read_paths_settings
from perdura.app.config.scoped_settings import (
    ScopedSettingsPatch,
)
from perdura.app.config.sections.execution import (
    ExecutionSettingsView,
)
from perdura.app.config.sections.notifications import NotificationSettingsView
from perdura.app.config.sections.profile import ProfileSettingsView
from perdura.contracts.config.models import ModelSettingsView
from perdura.contracts.config.sections.secrets import SecretsSettingsView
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
from perdura.kernel.execution.profile_config import RetryConfig
from perdura.kernel.instance.settings_models import (
    InstanceSettingField,
    InstanceSettingsState,
)
from perdura.primitive.identities import ContextId, InferenceAddress


class ScopedSettingsPatchRejected(ValueError):
    """A ScopedSettingsPatch declares a field its target scope does not support."""


@dataclass(frozen=True)
class _FieldDef:
    key: DashboardSettingsFieldKey
    section: str
    control_kind: str
    editable: bool
    secret: bool
    supported_scopes: tuple[OwnerScopeKind, ...] = ()


@dataclass(frozen=True)
class _ScopedSettingsInstanceState:
    paths: PathsSettingsView
    execution: ExecutionSettingsView
    profile: ProfileSettingsView
    notifications: NotificationSettingsView
    models: ModelSettingsView
    secrets: SecretsSettingsView
    diagnostics: InstanceSettingsState


_INSTANCE_FIELD_BY_DOCUMENT_KEY: dict[
    DashboardSettingsFieldKey, InstanceSettingField
] = {
    DashboardSettingsFieldKey.DIAGNOSTICS_TRACE_ENABLED: InstanceSettingField.TRACE_ENABLED,
    DashboardSettingsFieldKey.DIAGNOSTICS_RETENTION_MAX_DIAGNOSTICS: InstanceSettingField.RETENTION_MAX_DIAGNOSTICS,
    DashboardSettingsFieldKey.DIAGNOSTICS_EVALUATION_PRESET: InstanceSettingField.EVALUATION_PRESET,
    DashboardSettingsFieldKey.PROFILE_USER_TIMEZONE: InstanceSettingField.USER_TIMEZONE,
    DashboardSettingsFieldKey.NOTIFICATIONS_INTERACTION_POPUP_ENABLED: (
        InstanceSettingField.INTERACTION_POPUP_ENABLED
    ),
    DashboardSettingsFieldKey.NOTIFICATIONS_INTERACTION_SOUND_ENABLED: (
        InstanceSettingField.INTERACTION_SOUND_ENABLED
    ),
    DashboardSettingsFieldKey.MODELS_DEFAULT_MODEL_ID: InstanceSettingField.DEFAULT_MODEL_ID,
    DashboardSettingsFieldKey.MODELS_MODELS: InstanceSettingField.MODELS,
    DashboardSettingsFieldKey.EXECUTION_TEMPERATURE: InstanceSettingField.TEMPERATURE,
    DashboardSettingsFieldKey.EXECUTION_SEED: InstanceSettingField.SEED,
    DashboardSettingsFieldKey.EXECUTION_CONTEXT_BUDGET_MEASURED_FACTOR: (
        InstanceSettingField.CONTEXT_BUDGET_MEASURED_FACTOR
    ),
    DashboardSettingsFieldKey.EXECUTION_CONTEXT_BUDGET_ESTIMATED_FACTOR: (
        InstanceSettingField.CONTEXT_BUDGET_ESTIMATED_FACTOR
    ),
    DashboardSettingsFieldKey.EXECUTION_CODE_CONTEXT_KEEP_STEPS: InstanceSettingField.CODE_CONTEXT_KEEP_STEPS,
    DashboardSettingsFieldKey.EXECUTION_OBSERVATION_WINDOW: InstanceSettingField.OBSERVATION_WINDOW,
    DashboardSettingsFieldKey.EXECUTION_OBSERVATION_WINDOW_CEILING: (
        InstanceSettingField.OBSERVATION_WINDOW_CEILING
    ),
    DashboardSettingsFieldKey.EXECUTION_RETRY: InstanceSettingField.RETRY,
    DashboardSettingsFieldKey.EXECUTION_SANDBOX: InstanceSettingField.SANDBOX,
    DashboardSettingsFieldKey.EXECUTION_APPROVAL: InstanceSettingField.APPROVAL,
    DashboardSettingsFieldKey.EXECUTION_NETWORK: InstanceSettingField.NETWORK,
    DashboardSettingsFieldKey.EXECUTION_SUBAGENTS_ENABLED: (
        InstanceSettingField.SUBAGENTS_ENABLED
    ),
}


_SETTINGS_FIELD_BY_DOCUMENT_KEY: dict[DashboardSettingsFieldKey, str] = {
    key: field.value for key, field in _INSTANCE_FIELD_BY_DOCUMENT_KEY.items()
}
"""The declared setting each document entry presents."""

_DOCUMENT_KEY_BY_SETTINGS_FIELD: dict[str, DashboardSettingsFieldKey] = {
    name: key for key, name in _SETTINGS_FIELD_BY_DOCUMENT_KEY.items()
}


def _declared_dependency(
    key: DashboardSettingsFieldKey,
) -> DashboardSettingsFieldKey | None:
    """The document entry of the field this entry's declared setting depends on."""

    name = _SETTINGS_FIELD_BY_DOCUMENT_KEY.get(key)
    if name is None:
        return None
    prerequisite = SETTINGS_FIELD_BY_NAME[name].depends_on
    return (
        None if prerequisite is None else _DOCUMENT_KEY_BY_SETTINGS_FIELD[prerequisite]
    )


_FIELD_PRESENTATION: tuple[_FieldDef, ...] = (
    _FieldDef(
        key=DashboardSettingsFieldKey.DIAGNOSTICS_TRACE_ENABLED,
        section="diagnostics",
        control_kind="boolean",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.DIAGNOSTICS_RETENTION_MAX_DIAGNOSTICS,
        section="diagnostics",
        control_kind="number",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.DIAGNOSTICS_EVALUATION_PRESET,
        section="diagnostics",
        control_kind="boolean",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.PROFILE_USER_TIMEZONE,
        section="profile",
        control_kind="timezone",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.NOTIFICATIONS_INTERACTION_POPUP_ENABLED,
        section="notifications",
        control_kind="boolean",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.NOTIFICATIONS_INTERACTION_SOUND_ENABLED,
        section="notifications",
        control_kind="boolean",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.MODELS_DEFAULT_MODEL_ID,
        section="models",
        control_kind="model_id",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.MODELS_MODELS,
        section="models",
        control_kind="model_registry",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_TEMPERATURE,
        section="execution",
        control_kind="number",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_SEED,
        section="execution",
        control_kind="number",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_CONTEXT_BUDGET_MEASURED_FACTOR,
        section="execution",
        control_kind="number",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_CONTEXT_BUDGET_ESTIMATED_FACTOR,
        section="execution",
        control_kind="number",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_CODE_CONTEXT_KEEP_STEPS,
        section="execution",
        control_kind="number",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_OBSERVATION_WINDOW,
        section="execution",
        control_kind="number",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_OBSERVATION_WINDOW_CEILING,
        section="execution",
        control_kind="number",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_RETRY,
        section="execution",
        control_kind="retry",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_SANDBOX,
        section="execution",
        control_kind="sandbox",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_APPROVAL,
        section="execution",
        control_kind="approval",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_NETWORK,
        section="execution",
        control_kind="network",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_SUBAGENTS_ENABLED,
        section="execution",
        control_kind="boolean",
        editable=True,
        secret=False,
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.EXECUTION_ALWAYS_ALLOW,
        section="execution",
        control_kind="always_allow",
        editable=True,
        secret=False,
        supported_scopes=(OwnerScopeKind.INSTANCE,),
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.SECRETS_LOCATORS,
        section="secrets",
        control_kind="secret_locators",
        editable=False,
        secret=True,
        supported_scopes=(
            OwnerScopeKind.INSTANCE,
            OwnerScopeKind.CONTEXT,
        ),
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.SYSTEM_REPO_ROOT,
        section="system",
        control_kind="path",
        editable=False,
        secret=False,
        supported_scopes=(OwnerScopeKind.INSTANCE,),
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.SYSTEM_INSTANCE_DIR,
        section="system",
        control_kind="path",
        editable=False,
        secret=False,
        supported_scopes=(OwnerScopeKind.INSTANCE,),
    ),
    _FieldDef(
        key=DashboardSettingsFieldKey.SYSTEM_CONFIG_PATH,
        section="system",
        control_kind="path",
        editable=False,
        secret=False,
        supported_scopes=(OwnerScopeKind.INSTANCE,),
    ),
)


def _with_declared_scopes(field_def: _FieldDef) -> _FieldDef:
    """Give one settings field the scopes the settings field list declares.

    A document entry adds presentation to a declared setting; which scopes may
    state it is read from the declaration. An entry that is not a setting (a
    path, the secret locators) states its own.
    """

    name = _SETTINGS_FIELD_BY_DOCUMENT_KEY.get(field_def.key)
    if name is None:
        if not field_def.supported_scopes:
            raise ValueError(
                "scoped_settings_document.py: a document entry that is not a "
                f"declared setting states its scopes; key={field_def.key.value!r}"
            )
        return field_def
    if field_def.supported_scopes:
        raise ValueError(
            "scoped_settings_document.py: a declared setting takes its scopes "
            f"from SETTINGS_FIELDS; key={field_def.key.value!r}"
        )
    return replace(
        field_def,
        supported_scopes=SETTINGS_FIELD_BY_NAME[name].settings_plane_scopes,
    )


_FIELD_DEFS: tuple[_FieldDef, ...] = tuple(
    _with_declared_scopes(field_def) for field_def in _FIELD_PRESENTATION
)


def build_context_settings_surfaces() -> tuple[DashboardSettingsSurfaceView, ...]:
    scope = OwnerScopeKind.CONTEXT
    return (
        _surface(
            id=DashboardSettingsSurfaceId.GENERAL,
            groups=(
                _group(
                    id=DashboardSettingsGroupId.PROFILE,
                    kind=DashboardSettingsGroupKind.SCOPED_FIELDS,
                    field_keys=_section_field_keys("profile", scope),
                ),
            ),
        ),
        _surface(
            id=DashboardSettingsSurfaceId.MODELS,
            groups=(
                _group(
                    id=DashboardSettingsGroupId.DEFAULT_MODEL,
                    kind=DashboardSettingsGroupKind.DEFAULT_MODEL,
                    field_keys=(DashboardSettingsFieldKey.MODELS_DEFAULT_MODEL_ID,),
                ),
            ),
        ),
        _surface(
            id=DashboardSettingsSurfaceId.SECRETS,
            groups=(
                _group(
                    id=DashboardSettingsGroupId.ADD_CREDENTIAL,
                    kind=DashboardSettingsGroupKind.ADD_CREDENTIAL,
                ),
                _group(
                    id=DashboardSettingsGroupId.STORED_CREDENTIALS,
                    kind=DashboardSettingsGroupKind.STORED_CREDENTIALS,
                    field_keys=_section_field_keys("secrets", scope),
                ),
            ),
        ),
        _surface(
            id=DashboardSettingsSurfaceId.EXECUTION,
            groups=(
                _group(
                    id=DashboardSettingsGroupId.CONTEXT,
                    kind=DashboardSettingsGroupKind.SCOPED_FIELDS,
                    field_keys=_section_field_keys("execution", scope),
                ),
            ),
        ),
    )


def build_instance_settings_surfaces() -> tuple[DashboardSettingsSurfaceView, ...]:
    scope = OwnerScopeKind.INSTANCE
    update_group = _group(
        id=DashboardSettingsGroupId.PRODUCT_UPDATES,
        kind=DashboardSettingsGroupKind.PRODUCT_UPDATES,
    )
    return (
        _surface(
            id=DashboardSettingsSurfaceId.GENERAL,
            groups=(
                _group(
                    id=DashboardSettingsGroupId.PROFILE,
                    kind=DashboardSettingsGroupKind.SCOPED_FIELDS,
                    field_keys=_section_field_keys("profile", scope),
                ),
                _group(
                    id=DashboardSettingsGroupId.NOTIFICATION_PREFERENCES,
                    kind=DashboardSettingsGroupKind.SCOPED_FIELDS,
                    field_keys=_section_field_keys("notifications", scope),
                ),
                update_group,
                _group(
                    id=DashboardSettingsGroupId.SETUP_ENTRY,
                    kind=DashboardSettingsGroupKind.SETUP_ENTRY,
                ),
            ),
        ),
        _surface(
            id=DashboardSettingsSurfaceId.PERMISSIONS,
            groups=(
                _group(
                    id=DashboardSettingsGroupId.POLICY,
                    kind=DashboardSettingsGroupKind.SCOPED_FIELDS,
                    field_keys=(
                        DashboardSettingsFieldKey.EXECUTION_SANDBOX,
                        DashboardSettingsFieldKey.EXECUTION_APPROVAL,
                        DashboardSettingsFieldKey.EXECUTION_NETWORK,
                        DashboardSettingsFieldKey.EXECUTION_ALWAYS_ALLOW,
                    ),
                ),
            ),
        ),
        _surface(
            id=DashboardSettingsSurfaceId.CONNECTION,
            groups=(
                _group(
                    id=DashboardSettingsGroupId.CONNECTIONS,
                    kind=DashboardSettingsGroupKind.CONNECTIONS,
                ),
            ),
        ),
        _surface(
            id=DashboardSettingsSurfaceId.EXECUTION,
            groups=(
                _group(
                    id=DashboardSettingsGroupId.INFERENCE,
                    kind=DashboardSettingsGroupKind.SCOPED_FIELDS,
                    field_keys=(
                        DashboardSettingsFieldKey.EXECUTION_TEMPERATURE,
                        DashboardSettingsFieldKey.EXECUTION_SEED,
                    ),
                ),
                _group(
                    id=DashboardSettingsGroupId.CONTEXT,
                    kind=DashboardSettingsGroupKind.SCOPED_FIELDS,
                    field_keys=(
                        DashboardSettingsFieldKey.EXECUTION_CONTEXT_BUDGET_MEASURED_FACTOR,
                        DashboardSettingsFieldKey.EXECUTION_CONTEXT_BUDGET_ESTIMATED_FACTOR,
                        DashboardSettingsFieldKey.EXECUTION_CODE_CONTEXT_KEEP_STEPS,
                        DashboardSettingsFieldKey.EXECUTION_OBSERVATION_WINDOW,
                        DashboardSettingsFieldKey.EXECUTION_OBSERVATION_WINDOW_CEILING,
                        DashboardSettingsFieldKey.EXECUTION_RETRY,
                    ),
                ),
                _group(
                    id=DashboardSettingsGroupId.SUBAGENTS,
                    kind=DashboardSettingsGroupKind.SCOPED_FIELDS,
                    field_keys=(DashboardSettingsFieldKey.EXECUTION_SUBAGENTS_ENABLED,),
                ),
            ),
        ),
        _surface(
            id=DashboardSettingsSurfaceId.MODELS,
            groups=(
                _group(
                    id=DashboardSettingsGroupId.DEFAULT_MODEL,
                    kind=DashboardSettingsGroupKind.DEFAULT_MODEL,
                    field_keys=(DashboardSettingsFieldKey.MODELS_DEFAULT_MODEL_ID,),
                ),
                _group(
                    id=DashboardSettingsGroupId.MODEL_REGISTRY,
                    kind=DashboardSettingsGroupKind.MODEL_REGISTRY,
                    field_keys=(DashboardSettingsFieldKey.MODELS_MODELS,),
                ),
            ),
        ),
        _surface(
            id=DashboardSettingsSurfaceId.SECRETS,
            groups=(
                _group(
                    id=DashboardSettingsGroupId.ADD_CREDENTIAL,
                    kind=DashboardSettingsGroupKind.ADD_CREDENTIAL,
                ),
                _group(
                    id=DashboardSettingsGroupId.STORED_CREDENTIALS,
                    kind=DashboardSettingsGroupKind.STORED_CREDENTIALS,
                    field_keys=_section_field_keys("secrets", scope),
                ),
            ),
        ),
        _surface(
            id=DashboardSettingsSurfaceId.DIAGNOSTICS,
            groups=(
                _group(
                    id=DashboardSettingsGroupId.DIAGNOSTICS_CAPTURE,
                    kind=DashboardSettingsGroupKind.SCOPED_FIELDS,
                    field_keys=_section_field_keys("diagnostics", scope),
                ),
                _group(
                    id=DashboardSettingsGroupId.SYSTEM_PATHS,
                    kind=DashboardSettingsGroupKind.SYSTEM_PATHS,
                    field_keys=tuple(
                        field.key
                        for field in _FIELD_DEFS
                        if field.section == "system"
                        and field.control_kind == "path"
                        and scope in field.supported_scopes
                    ),
                ),
            ),
        ),
    )


def _section_field_keys(
    section: str, scope: OwnerScopeKind
) -> tuple[DashboardSettingsFieldKey, ...]:
    return tuple(
        field.key
        for field in _FIELD_DEFS
        if field.section == section and scope in field.supported_scopes
    )


def _surface(
    *,
    id: DashboardSettingsSurfaceId,
    groups: tuple[DashboardSettingsGroupView, ...],
) -> DashboardSettingsSurfaceView:
    return DashboardSettingsSurfaceView(
        id=id,
        groups=groups,
    )


def _group(
    *,
    id: DashboardSettingsGroupId,
    kind: DashboardSettingsGroupKind,
    field_keys: tuple[DashboardSettingsFieldKey, ...] = (),
) -> DashboardSettingsGroupView:
    return DashboardSettingsGroupView(
        id=id,
        kind=kind,
        field_keys=field_keys,
    )


def require_patch_scope_support(
    *,
    scope: OwnerScopeKind,
    patch: ScopedSettingsPatch,
) -> None:
    unsupported_keys = [
        field_def.key
        for field_def in _FIELD_DEFS
        if scoped_patch_declares_field(patch, field_def.key)
        and scope not in field_def.supported_scopes
    ]
    if not unsupported_keys:
        return
    unsupported_fields = ", ".join(sorted(unsupported_keys))
    raise ScopedSettingsPatchRejected(
        f"Scoped settings patch declares unsupported field(s) for {scope.value}: "
        f"{unsupported_fields}"
    )


def scoped_patch_declares_field(
    patch: ScopedSettingsPatch | None,
    key: DashboardSettingsFieldKey,
) -> bool:
    if patch is None:
        return False
    if key.startswith("diagnostics."):
        return (
            patch.diagnostics is not None
            and key.removeprefix("diagnostics.") in patch.diagnostics.model_fields_set
        )
    if key == DashboardSettingsFieldKey.PROFILE_USER_TIMEZONE:
        return (
            patch.profile is not None
            and "user_timezone" in patch.profile.model_fields_set
        )
    if key.startswith("notifications."):
        if patch.notifications is None:
            return False
        notification_field = key.removeprefix("notifications.")
        return notification_field in patch.notifications.model_fields_set
    if key == DashboardSettingsFieldKey.MODELS_DEFAULT_MODEL_ID:
        return (
            patch.models is not None
            and "default_model_id" in patch.models.model_fields_set
        )
    if key == DashboardSettingsFieldKey.MODELS_MODELS:
        return patch.models is not None and "models" in patch.models.model_fields_set
    if not key.startswith("execution.") or patch.execution is None:
        return False
    execution_field = key.removeprefix("execution.")
    return execution_field in patch.execution.model_fields_set


def _field_metadata(
    field_def: _FieldDef,
    *,
    scope: OwnerScopeKind,
    provider_options_catalog: ProviderOptionsCatalogView,
    instance_model_ids: tuple[str, ...],
) -> JsonValue | None:
    setting_name = _SETTINGS_FIELD_BY_DOCUMENT_KEY.get(field_def.key)
    if (
        scope is OwnerScopeKind.INSTANCE
        and setting_name is not None
        and SETTINGS_FIELD_BY_NAME[setting_name].restart_required
    ):
        return {"restart_required": True}
    if field_def.key == DashboardSettingsFieldKey.MODELS_DEFAULT_MODEL_ID:
        available_model_ids: list[JsonValue] = list(instance_model_ids)
        return {"available_model_ids": available_model_ids}
    if field_def.key != DashboardSettingsFieldKey.MODELS_MODELS:
        return None
    provider_details: list[JsonValue] = [
        _provider_descriptor_metadata(descriptor)
        for descriptor in provider_options_catalog.protocol_details
    ]
    metadata: dict[str, JsonValue] = {"protocol_details": provider_details}
    return metadata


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


def _merge_field_metadata(
    *,
    key: DashboardSettingsFieldKey,
    base_metadata: JsonValue | None,
    secret_field_state: ScopedSecretFieldState | None,
) -> JsonValue | None:
    if key != DashboardSettingsFieldKey.SECRETS_LOCATORS or secret_field_state is None:
        return base_metadata
    if base_metadata is None:
        return secret_field_state.metadata
    if secret_field_state.metadata is None:
        return base_metadata
    if not isinstance(base_metadata, dict) or not isinstance(
        secret_field_state.metadata, dict
    ):
        return base_metadata
    return {**base_metadata, **secret_field_state.metadata}


def _field_value_from_instance_state(
    state: _ScopedSettingsInstanceState,
    key: DashboardSettingsFieldKey,
) -> JsonValue | None:
    setting_name = _SETTINGS_FIELD_BY_DOCUMENT_KEY.get(key)
    if (
        setting_name is not None
        and SETTINGS_FIELD_BY_NAME[setting_name].restart_required
    ):
        return state.diagnostics.model_dump(mode="json")[setting_name]
    if key == DashboardSettingsFieldKey.PROFILE_USER_TIMEZONE:
        return state.profile.user_timezone
    if key == DashboardSettingsFieldKey.NOTIFICATIONS_INTERACTION_POPUP_ENABLED:
        return state.notifications.interaction_popup_enabled
    if key == DashboardSettingsFieldKey.NOTIFICATIONS_INTERACTION_SOUND_ENABLED:
        return state.notifications.interaction_sound_enabled
    if key == DashboardSettingsFieldKey.MODELS_DEFAULT_MODEL_ID:
        return state.models.default_model_id
    if key == DashboardSettingsFieldKey.MODELS_MODELS:
        return [model.model_dump(mode="json") for model in state.models.models]
    if key == DashboardSettingsFieldKey.EXECUTION_TEMPERATURE:
        return state.execution.temperature
    if key == DashboardSettingsFieldKey.EXECUTION_SEED:
        return state.execution.seed
    if key == DashboardSettingsFieldKey.EXECUTION_CONTEXT_BUDGET_MEASURED_FACTOR:
        return state.execution.context_budget_measured_factor
    if key == DashboardSettingsFieldKey.EXECUTION_CONTEXT_BUDGET_ESTIMATED_FACTOR:
        return state.execution.context_budget_estimated_factor
    if key == DashboardSettingsFieldKey.EXECUTION_CODE_CONTEXT_KEEP_STEPS:
        return state.execution.code_context_keep_steps
    if key == DashboardSettingsFieldKey.EXECUTION_OBSERVATION_WINDOW:
        return state.execution.observation_window
    if key == DashboardSettingsFieldKey.EXECUTION_OBSERVATION_WINDOW_CEILING:
        return state.execution.observation_window_ceiling
    if key == DashboardSettingsFieldKey.EXECUTION_RETRY:
        return state.execution.retry.model_dump(mode="json")
    if key == DashboardSettingsFieldKey.EXECUTION_SANDBOX:
        return state.execution.sandbox.value
    if key == DashboardSettingsFieldKey.EXECUTION_APPROVAL:
        return state.execution.approval.value
    if key == DashboardSettingsFieldKey.EXECUTION_NETWORK:
        return state.execution.network
    if key == DashboardSettingsFieldKey.EXECUTION_SUBAGENTS_ENABLED:
        return state.execution.subagents_enabled
    if key == DashboardSettingsFieldKey.EXECUTION_ALWAYS_ALLOW:
        return [entry.model_dump(mode="json") for entry in state.execution.always_allow]
    if key == DashboardSettingsFieldKey.SECRETS_LOCATORS:
        return [locator.model_dump(mode="json") for locator in state.secrets.locators]
    if key == DashboardSettingsFieldKey.SYSTEM_REPO_ROOT:
        return state.paths.repo_root
    if key == DashboardSettingsFieldKey.SYSTEM_INSTANCE_DIR:
        return state.paths.instance_dir
    if key == DashboardSettingsFieldKey.SYSTEM_CONFIG_PATH:
        return state.paths.config_path
    raise ValueError(f"Unknown scoped settings field key: {key}")


def _instance_has_field(
    key: DashboardSettingsFieldKey,
    instance_explicit_fields: frozenset[InstanceSettingField],
    has_instance_secrets: bool,
) -> bool:
    setting_field = _INSTANCE_FIELD_BY_DOCUMENT_KEY.get(key)
    if setting_field is not None:
        return setting_field in instance_explicit_fields
    if key == DashboardSettingsFieldKey.SECRETS_LOCATORS:
        return has_instance_secrets
    return False


def _read_instance_scoped_settings_state(
    config_service,
    *,
    instance_settings: InstanceSettingsState,
    secrets: SecretsSettingsView,
) -> _ScopedSettingsInstanceState:
    return _ScopedSettingsInstanceState(
        paths=read_paths_settings(config_service.storage),
        diagnostics=instance_settings,
        execution=ExecutionSettingsView(
            temperature=instance_settings.temperature,
            seed=instance_settings.seed,
            context_budget_measured_factor=(
                instance_settings.context_budget_measured_factor
            ),
            context_budget_estimated_factor=(
                instance_settings.context_budget_estimated_factor
            ),
            code_context_keep_steps=instance_settings.code_context_keep_steps,
            observation_window=instance_settings.observation_window,
            observation_window_ceiling=instance_settings.observation_window_ceiling,
            retry=RetryConfig.model_validate(
                instance_settings.retry.model_dump(mode="python")
            ),
            sandbox=instance_settings.sandbox,
            approval=instance_settings.approval,
            network=instance_settings.network,
            subagents_enabled=instance_settings.subagents_enabled,
            always_allow=instance_settings.always_allow,
        ),
        profile=ProfileSettingsView(
            user_timezone=instance_settings.user_timezone,
        ),
        notifications=NotificationSettingsView(
            interaction_popup_enabled=instance_settings.interaction_popup_enabled,
            interaction_sound_enabled=instance_settings.interaction_sound_enabled,
        ),
        models=project_model_settings_view(instance_settings),
        secrets=secrets,
    )


__all__ = [
    "ScopedSettingsPatchRejected",
    "build_context_settings_surfaces",
    "build_instance_settings_document",
    "build_instance_settings_surfaces",
    "require_patch_scope_support",
    "scoped_patch_declares_field",
]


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
    """Project native provenance through the sole settings field/control registry."""
    leaf = configuration.lineage[-1]
    if leaf.context_id != context_id:
        raise ValueError("Settings configuration belongs to another Context")
    fields: list[DashboardScopedSettingsFieldView] = []
    effective = configuration.settings.model_dump(mode="json")
    for declaration in _FIELD_DEFS:
        if OwnerScopeKind.CONTEXT not in declaration.supported_scopes:
            continue
        name = _SETTINGS_FIELD_BY_DOCUMENT_KEY.get(declaration.key)
        if declaration.key is DashboardSettingsFieldKey.SECRETS_LOCATORS:
            fields.append(
                DashboardScopedSettingsFieldView(
                    key=declaration.key,
                    section=declaration.section,
                    control_kind=declaration.control_kind,
                    editable=False,
                    secret=True,
                    supported_scopes=declaration.supported_scopes,
                    metadata=secret_field_state.metadata,
                    local_value=[
                        item.model_dump(mode="json")
                        for item in secret_field_state.local_locators
                    ],
                    effective_value=[
                        item.model_dump(mode="json")
                        for item in secret_field_state.effective_locators
                    ],
                    inherited_from=secret_field_state.inherited_from,
                )
            )
            continue
        if name is None or name not in effective:
            continue
        origin = configuration.origin_for(name)
        source_scope = configuration.scope_for(name)
        fields.append(
            DashboardScopedSettingsFieldView(
                key=declaration.key,
                section=declaration.section,
                control_kind=declaration.control_kind,
                editable=declaration.editable and not read_only,
                secret=declaration.secret,
                supported_scopes=declaration.supported_scopes,
                metadata=_field_metadata(
                    declaration,
                    scope=OwnerScopeKind.CONTEXT,
                    provider_options_catalog=provider_options_catalog,
                    instance_model_ids=instance_model_ids,
                ),
                depends_on=_declared_dependency(declaration.key),
                local_value=effective[name] if origin == leaf else None,
                effective_value=effective[name],
                inherited_from=(
                    ConfigValueSource.CONTEXT
                    if source_scope is OwnerScopeKind.CONTEXT
                    else ConfigValueSource.INSTANCE
                    if source_scope is OwnerScopeKind.INSTANCE
                    else ConfigValueSource.BUILTIN
                ),
                origin=origin,
            )
        )
    return DashboardScopedSettingsDocumentView(
        scope=OwnerScopeKind.CONTEXT,
        context_id=context_id,
        inference_id=inference_id,
        revision=leaf.revision,
        lineage=configuration.lineage,
        read_only=read_only,
        surfaces=build_context_settings_surfaces(),
        fields=tuple(fields),
    )


def build_instance_settings_document(
    *,
    config_service,
    instance_settings: InstanceSettingsState,
    surfaces: tuple[DashboardSettingsSurfaceView, ...],
    secret_field_state: ScopedSecretFieldState,
) -> DashboardScopedSettingsDocumentView:
    """Instance administration uses its own explicit values and the same controls."""
    values = _read_instance_scoped_settings_state(
        config_service,
        instance_settings=instance_settings,
        secrets=SecretsSettingsView(),
    )
    explicit = frozenset(instance_settings.explicit_fields)
    fields = []
    for field in _FIELD_DEFS:
        if OwnerScopeKind.INSTANCE not in field.supported_scopes:
            continue
        is_explicit = _instance_has_field(
            field.key, explicit, bool(instance_settings.secret_bindings)
        )
        effective = _field_value_from_instance_state(values, field.key)
        local = effective if is_explicit else None
        source = (
            ConfigValueSource.INSTANCE if is_explicit else ConfigValueSource.BUILTIN
        )
        if field.key is DashboardSettingsFieldKey.SECRETS_LOCATORS:
            local = [
                item.model_dump(mode="json")
                for item in secret_field_state.local_locators
            ]
            effective = [
                item.model_dump(mode="json")
                for item in secret_field_state.effective_locators
            ]
            source = secret_field_state.inherited_from
        metadata = _merge_field_metadata(
            key=field.key,
            base_metadata=_field_metadata(
                field,
                scope=OwnerScopeKind.INSTANCE,
                provider_options_catalog=config_service.provider_options_catalog(),
                instance_model_ids=tuple(
                    str(item.model_id) for item in values.models.models
                ),
            ),
            secret_field_state=secret_field_state,
        )
        fields.append(
            DashboardScopedSettingsFieldView(
                key=field.key,
                section=field.section,
                control_kind=field.control_kind,
                editable=field.editable,
                secret=field.secret,
                supported_scopes=field.supported_scopes,
                metadata=metadata,
                depends_on=_declared_dependency(field.key),
                local_value=local,
                effective_value=effective,
                inherited_from=source,
            )
        )
    return DashboardScopedSettingsDocumentView(
        scope=OwnerScopeKind.INSTANCE, surfaces=surfaces, fields=tuple(fields)
    )


def context_settings_intent(
    patch: ScopedSettingsPatch,
) -> tuple[ExecutionSettings, tuple[str, ...]]:
    """Translate the existing controls into explicitly selected typed declarations."""
    require_patch_scope_support(scope=OwnerScopeKind.CONTEXT, patch=patch)
    values: dict[str, object] = {}
    for field in _FIELD_DEFS:
        if not scoped_patch_declares_field(patch, field.key):
            continue
        name = _SETTINGS_FIELD_BY_DOCUMENT_KEY.get(field.key)
        if name is None or name not in ExecutionSettings.model_fields:
            raise ScopedSettingsPatchRejected(f"Context cannot declare {field.key}")
        section = getattr(patch, field.section)
        values[name] = getattr(section, name)
    if not values:
        raise ScopedSettingsPatchRejected("Context settings patch has no declarations")
    return ExecutionSettings.model_validate(values), tuple(sorted(values))
