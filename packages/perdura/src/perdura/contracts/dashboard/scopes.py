"""Typed Dashboard settings scope and provenance payloads."""

from __future__ import annotations

from enum import StrEnum, unique

from perdura.abi.context import ContextRevision
from perdura.abi.execution.settings_fields import ALWAYS_ALLOW_FIELD, OPERATOR_FIELDS
from perdura.abi.json import JsonValue
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.primitive.identities import ContextId, InferenceAddress
from pydantic import BaseModel, ConfigDict


class ConfigValueSource(StrEnum):
    BUILTIN = "builtin"
    INSTANCE = "instance"
    CONTEXT = "context"


# The settings identities the Runtime's settings document may name. They are
# closed so the generated Dashboard schema enumerates them and the Dashboard's
# presentation of each one is checked by its typecheck, not discovered on an
# operator's screen.


@unique
class DashboardSettingsSurfaceId(StrEnum):
    """One Settings surface the document declares."""

    GENERAL = "general"
    PERMISSIONS = "permissions"
    CONNECTION = "connection"
    EXECUTION = "execution"
    MODELS = "models"
    SECRETS = "secrets"  # pragma: allowlist secret
    DIAGNOSTICS = "diagnostics"


@unique
class DashboardSettingsGroupId(StrEnum):
    """One group within a Settings surface."""

    PROFILE = "profile"
    POLICY = "policy"
    DEFAULT_MODEL = "default-model"
    ADD_CREDENTIAL = "add-secret"
    STORED_CREDENTIALS = "stored-secrets"
    PRODUCT_UPDATES = "product-updates"
    NOTIFICATION_PREFERENCES = "notification-preferences"
    DIAGNOSTICS_CAPTURE = "diagnostics-capture"
    SETUP_ENTRY = "setup-entry"
    CONNECTIONS = "connections"
    SYSTEM_PATHS = "system-paths"
    INFERENCE = "inference"
    CONTEXT = "context"
    SUBAGENTS = "subagents"
    MODEL_REGISTRY = "model-registry"


@unique
class DashboardSettingsFieldKey(StrEnum):
    """One setting the document carries, as section.name."""

    # The settings SETTINGS_FIELDS declares; the members below are not settings.
    vars().update(
        {
            f"{section}_{field.name}".upper(): f"{section}.{field.name}"
            for section in (
                "profile",
                "diagnostics",
                "notifications",
                "models",
                "execution",
            )
            for field in OPERATOR_FIELDS
            if field.group is not None
            and field.group.section == section
            and field is not ALWAYS_ALLOW_FIELD
        }
    )
    EXECUTION_ALWAYS_ALLOW = "execution.always_allow"
    SECRETS_LOCATORS = "secrets.locators"  # pragma: allowlist secret
    SYSTEM_REPO_ROOT = "system.repo_root"
    SYSTEM_INSTANCE_DIR = "system.instance_dir"
    SYSTEM_CONFIG_PATH = "system.config_path"


class DashboardSettingsGroupKind(StrEnum):
    SCOPED_FIELDS = "scoped-fields"
    CONNECTIONS = "connections"
    PRODUCT_UPDATES = "product-updates"
    SYSTEM_PATHS = "system-paths"
    SETUP_ENTRY = "setup-entry"
    DEFAULT_MODEL = "default-model"
    MODEL_REGISTRY = "model-registry"
    ADD_CREDENTIAL = "add-secret"
    STORED_CREDENTIALS = "stored-secrets"


class DashboardSettingsGroupView(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: DashboardSettingsGroupId
    kind: DashboardSettingsGroupKind
    field_keys: tuple[DashboardSettingsFieldKey, ...] = ()


class DashboardSettingsSurfaceView(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: DashboardSettingsSurfaceId
    groups: tuple[DashboardSettingsGroupView, ...]


class DashboardScopedSettingsFieldView(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: DashboardSettingsFieldKey
    section: str
    control_kind: str
    editable: bool
    secret: bool
    supported_scopes: tuple[OwnerScopeKind, ...]
    metadata: JsonValue | None = None
    depends_on: DashboardSettingsFieldKey | None = None
    local_value: JsonValue | None = None
    effective_value: JsonValue | None = None
    inherited_from: ConfigValueSource
    origin: ContextRevision | None = None


class DashboardScopedSettingsDocumentView(BaseModel):
    model_config = ConfigDict(frozen=True)

    scope: OwnerScopeKind
    context_id: ContextId | None = None
    inference_id: InferenceAddress | None = None
    lineage: tuple[ContextRevision, ...] = ()
    revision: int | None = None
    read_only: bool = False
    surfaces: tuple[DashboardSettingsSurfaceView, ...]
    fields: tuple[DashboardScopedSettingsFieldView, ...]


__all__ = [
    "ConfigValueSource",
    "DashboardScopedSettingsDocumentView",
    "DashboardScopedSettingsFieldView",
    "DashboardSettingsFieldKey",
    "DashboardSettingsGroupId",
    "DashboardSettingsGroupKind",
    "DashboardSettingsGroupView",
    "DashboardSettingsSurfaceId",
    "DashboardSettingsSurfaceView",
]
