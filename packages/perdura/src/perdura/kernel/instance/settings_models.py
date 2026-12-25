"""Instance settings commands, state, and durable Message payloads."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum, unique
from typing import Annotated, Self

from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.sandbox_policy import (
    AlwaysAllowEntry,
    ApprovalPolicy,
    migrate_persisted_security,
)
from perdura.abi.notice.message import (
    ExternalProtocolData,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.ownership import OwnerScopeKind, PluginBinding
from perdura.abi.plugin.provider import ReasoningEffort
from perdura.kernel.instance.plugins import InstancePluginConfiguration
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    SecretBindingId,
    SecretName,
    SecretRevision,
)
from perdura.primitive.identity_span import IdentitySpan
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

CHANGE_INSTANCE_SETTINGS_NAME = CommandName("instance.change_settings")
CHANGE_ALWAYS_ALLOW_NAME = CommandName("instance.change_always_allow")
SET_INSTANCE_SECRET_BINDING_NAME = CommandName("instance.set_secret_binding")
REMOVE_INSTANCE_SECRET_BINDING_NAME = CommandName("instance.remove_secret_binding")

INSTANCE_SETTINGS_CHANGED_NAME: MessageName = parse_message_name(
    "instance.settings_changed"
)
INSTANCE_SECRET_BINDING_SET_NAME: MessageName = parse_message_name(
    "instance.secret_binding_set"
)
INSTANCE_SECRET_BINDING_REMOVED_NAME: MessageName = parse_message_name(
    "instance.secret_binding_removed"
)


@dataclass(frozen=True)
class ResolvedSettings:
    """Execution settings together with the scope that states each field.

    A field absent from `origin`, or mapped to None, is stated by no scope: its
    value is the built-in or host-discovered default.
    """

    values: ExecutionSettings
    origin: Mapping[str, OwnerScopeKind | None]
    plugin_configurations: tuple[InstancePluginConfiguration, ...] = ()
    # The shipped core bindings. A Context whose stored disable removed the only
    # binding of a core plugin resolves it from these.
    core_bindings: tuple[PluginBinding, ...] = ()


@unique
class InstanceSettingField(StrEnum):
    DEFAULT_MODEL_ID = "default_model_id"
    SEED = "seed"
    TEMPERATURE = "temperature"
    MODELS = "models"
    CONTEXT_BUDGET_MEASURED_FACTOR = "context_budget_measured_factor"
    CONTEXT_BUDGET_ESTIMATED_FACTOR = "context_budget_estimated_factor"
    CODE_CONTEXT_KEEP_STEPS = "code_context_keep_steps"
    OBSERVATION_WINDOW = "observation_window"
    OBSERVATION_WINDOW_CEILING = "observation_window_ceiling"
    USER_TIMEZONE = "user_timezone"
    INTERACTION_POPUP_ENABLED = "interaction_popup_enabled"
    INTERACTION_SOUND_ENABLED = "interaction_sound_enabled"
    RETRY = "retry"
    TRACE_ENABLED = "trace_enabled"
    RETENTION_MAX_DIAGNOSTICS = "retention_max_diagnostics"
    EVALUATION_PRESET = "evaluation_preset"
    SANDBOX = "sandbox"
    APPROVAL = "approval"
    NETWORK = "network"
    SUBAGENTS_ENABLED = "subagents_enabled"


# The setting the host answers for when no scope has chosen one.
# Resetting it returns to the host's answer, which is what `None` reads as in
# the persisted record; every other field keeps its value and only leaves
# `explicit_fields`.
HOST_SUPPLIED_SETTING_FIELDS: frozenset[InstanceSettingField] = frozenset(
    {InstanceSettingField.USER_TIMEZONE}
)


class InstanceRetrySettings(BaseModel):
    """Instance-owned inference retry policy without transport concerns."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_attempts: int = Field(default=10, ge=1)
    wait_min: float = Field(default=1.0, ge=0.0)
    wait_max: float = Field(default=60.0, ge=0.0)
    wait_multiplier: float = Field(default=2.0, ge=0.0)
    # Mirrors RetryConfig.stream_idle_timeout_seconds. `extra="forbid"`
    # above means this model must carry every RetryConfig field the dynamic
    # settings round-trip (`settings_use_cases.py`'s `retry.model_dump()` ->
    # `InstanceRetrySettings.model_validate()`) dumps, or that round-trip
    # raises on this one instance-wide reliability number.
    stream_idle_timeout_seconds: float = Field(default=45.0, gt=0.0)

    @model_validator(mode="after")
    def _validate_wait_bounds(self) -> Self:
        if self.wait_max < self.wait_min:
            raise ValueError(
                "InstanceRetrySettings: wait_max must be greater than or equal "
                f"to wait_min; wait_min={self.wait_min!r} wait_max={self.wait_max!r}"
            )
        return self


class InstanceModelSettings(BaseModel):
    """One model definition accepted by the native settings writer."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_id: str
    model_name: str
    protocol: str
    input_price_per_1m: float = Field(default=0.0, ge=0.0)
    output_price_per_1m: float = Field(default=0.0, ge=0.0)
    context_window: int = Field(default=128_000, ge=1)
    api_base: str | None = None
    api_key_ref: SecretName | None = None
    args: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="model-provider-arguments"),
    ] = Field(default_factory=dict)
    stream: bool = True
    reasoning_effort: ReasoningEffort | None = None
    supports_image_input: bool | None = None
    supports_pdf_input: bool | None = None
    supports_audio_input: bool | None = None
    supports_video_input: bool | None = None

    @field_validator("model_id", "model_name", "protocol")
    @classmethod
    def _validate_required_text(cls, value: str) -> str:
        normalized = value.strip()
        if normalized == "":
            raise ValueError("InstanceModelSettings: value must be non-empty")
        return normalized

    @field_validator("args")
    @classmethod
    def _validate_provider_arguments(cls, value: JsonValue) -> JsonValue:
        if not isinstance(value, dict):
            raise ValueError(
                "InstanceModelSettings.args: expected a provider argument mapping; "
                f"value_type={type(value).__name__!r}"
            )
        return value

    @field_validator("api_key_ref")
    @classmethod
    def _validate_api_key_ref(cls, value: SecretName | None) -> SecretName | None:
        if value is None:
            return None
        return _validated_secret_name(value)


class InstanceModelRecord(InstanceModelSettings):
    """The model definition and the native fact that last changed it."""

    definition_message_id: MessageId = Field(min_length=1)


class InstanceSecretBinding(BaseModel):
    """A secret name bound only to an opaque backend revision."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SecretName
    binding_identity: SecretBindingId = Field(min_length=1)
    revision: SecretRevision

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: SecretName) -> SecretName:
        return _validated_secret_name(value)

    @field_validator("revision")
    @classmethod
    def _validate_revision(cls, value: SecretRevision) -> SecretRevision:
        return _validated_secret_revision(value)


class HostEnvironmentDefaults(BaseModel):
    """The built-in default the host this instance runs on contributes: its zone.

    Resolved once by the composition root and passed in. The kernel names the
    shape and never reads the environment for it: discovery is I/O, and a value
    read at each construction would give the same field different answers.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    timezone_name: str

    @field_validator("timezone_name")
    @classmethod
    def _validate_timezone_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError(
                "HostEnvironmentDefaults.timezone_name: expected a zone name; "
                f"received={value!r}"
            )
        return normalized


_OLD_RETENTION_KEY = "retention_max_traces"
_RETENTION_KEY = "retention_max_diagnostics"


def migrate_persisted_retention_key(data: object) -> object:
    """Rewrite the diagnostics retention key stored under its earlier name.

    Stored records, explicit-field lists and patches written before the rename
    carry `retention_max_traces`; the value keeps its meaning.
    """

    if not isinstance(data, dict):
        return data
    payload = dict(data)
    if _OLD_RETENTION_KEY in payload:
        old = payload.pop(_OLD_RETENTION_KEY)
        payload.setdefault(_RETENTION_KEY, old)
    for list_key in ("explicit_fields", "reset_fields"):
        entries = payload.get(list_key)
        if isinstance(entries, (list, tuple)):
            payload[list_key] = type(entries)(
                _RETENTION_KEY if str(entry) == _OLD_RETENTION_KEY else entry
                for entry in entries
            )
    return payload


class InstanceSettingsState(BaseModel):
    """Complete materialized instance settings and secret-binding slice."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    default_model_id: str = ""
    seed: int = 42
    temperature: float = 0.0
    models: tuple[InstanceModelRecord, ...] = ()
    context_budget_measured_factor: float = Field(default=0.95, gt=0.0, le=1.0)
    context_budget_estimated_factor: float = Field(default=0.92, gt=0.0, le=1.0)
    code_context_keep_steps: int = Field(default=10, ge=0)
    observation_window: int = Field(default=10, ge=0)
    observation_window_ceiling: int = Field(default=40, ge=0)
    user_timezone: str | None = None
    interaction_popup_enabled: bool = True
    interaction_sound_enabled: bool = False
    trace_enabled: bool = True
    retention_max_diagnostics: int = Field(default=500, ge=1)
    evaluation_preset: bool = False
    retry: InstanceRetrySettings = InstanceRetrySettings()
    sandbox: SandboxMode = SandboxMode.WORKSPACE_WRITE
    approval: ApprovalPolicy = ApprovalPolicy.ON_REQUEST
    network: bool = True
    subagents_enabled: bool = True
    always_allow: tuple[AlwaysAllowEntry, ...] = ()
    security_migration_notice: str | None = None
    explicit_fields: tuple[InstanceSettingField, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _migrate_removed_security_keys(cls, value: object) -> object:
        return migrate_persisted_security(migrate_persisted_retention_key(value))

    secret_bindings: tuple[InstanceSecretBinding, ...] = ()

    @field_validator("models")
    @classmethod
    def _canonical_models(
        cls,
        value: tuple[InstanceModelRecord, ...],
    ) -> tuple[InstanceModelRecord, ...]:
        return _canonical_model_settings(value)

    @field_validator("explicit_fields")
    @classmethod
    def _canonical_explicit_fields(
        cls,
        value: tuple[InstanceSettingField, ...],
    ) -> tuple[InstanceSettingField, ...]:
        return _canonical_setting_fields(value)

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> InstanceSettingsState | None:
        if not isinstance(previous, cls):
            return None
        # All inputs here use current field names and validated setting enums.
        # Legacy key migration belongs to the full validator at input and load.
        admitted = cls.model_construct(set(fields), **fields)
        try:
            if admitted.models is not previous.models:
                admitted = admitted.model_copy(
                    update={"models": _canonical_model_settings(admitted.models)}
                )
            if admitted.explicit_fields is not previous.explicit_fields:
                admitted = admitted.model_copy(
                    update={
                        "explicit_fields": _canonical_setting_fields(
                            admitted.explicit_fields
                        )
                    }
                )
            admitted._validate_setting_relationships()
        except ValueError:
            return None
        return admitted

    @model_validator(mode="after")
    def _require_valid_setting_relationships(self) -> Self:
        self._validate_setting_relationships()
        return self

    def _validate_setting_relationships(self) -> None:
        if (
            self.default_model_id
            and self.models
            and self.default_model_id not in {model.model_id for model in self.models}
        ):
            raise ValueError(
                "InstanceSettingsState: default_model_id must reference a configured "
                f"model; default_model_id={self.default_model_id!r} "
                f"available_models={sorted(model.model_id for model in self.models)!r}"
            )
        if self.observation_window_ceiling < self.observation_window:
            raise ValueError(
                "InstanceSettingsState: observation_window_ceiling must be "
                "greater than or equal to observation_window; "
                f"observation_window={self.observation_window!r} "
                f"observation_window_ceiling={self.observation_window_ceiling!r}"
            )


class InstanceSettingsPatch(BaseModel):
    """Non-empty partial update over only instance settings-owned fields."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    default_model_id: str | None = None
    seed: int | None = None
    temperature: float | None = None
    models: tuple[InstanceModelSettings, ...] | None = None
    context_budget_measured_factor: float | None = Field(default=None, gt=0.0, le=1.0)
    context_budget_estimated_factor: float | None = Field(default=None, gt=0.0, le=1.0)
    code_context_keep_steps: int | None = Field(default=None, ge=0)
    observation_window: int | None = Field(default=None, ge=0)
    observation_window_ceiling: int | None = Field(default=None, ge=0)
    user_timezone: str | None = None
    interaction_popup_enabled: bool | None = None
    interaction_sound_enabled: bool | None = None
    trace_enabled: bool | None = None
    retention_max_diagnostics: int | None = Field(default=None, ge=1)
    evaluation_preset: bool | None = None
    retry: InstanceRetrySettings | None = None
    sandbox: SandboxMode | None = None
    approval: ApprovalPolicy | None = None
    network: bool | None = None
    subagents_enabled: bool | None = None
    always_allow: tuple[AlwaysAllowEntry, ...] | None = None
    security_migration_notice: str | None = None
    reset_fields: tuple[InstanceSettingField, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _migrate_removed_security_keys(cls, value: object) -> object:
        return migrate_persisted_security(migrate_persisted_retention_key(value))

    @field_validator("models")
    @classmethod
    def _canonical_models(
        cls,
        value: tuple[InstanceModelSettings, ...] | None,
    ) -> tuple[InstanceModelSettings, ...] | None:
        if value is None:
            return None
        return _canonical_model_settings(value)

    @field_validator("reset_fields")
    @classmethod
    def _canonical_reset_fields(
        cls,
        value: tuple[InstanceSettingField, ...],
    ) -> tuple[InstanceSettingField, ...]:
        return _canonical_setting_fields(value)

    @model_validator(mode="after")
    def _require_change(self) -> Self:
        changed_fields = {
            field_name
            for field_name in self.model_fields_set
            if field_name != "reset_fields"
            if getattr(self, field_name) is not None
        }
        reset_field_names = {field.value for field in self.reset_fields}
        conflicting_fields = changed_fields & reset_field_names
        if conflicting_fields:
            conflicting_labels = [
                InstanceSettingField(field_name).name
                for field_name in sorted(conflicting_fields)
            ]
            raise ValueError(
                "InstanceSettingsPatch: "
                f"{', '.join(conflicting_labels)} cannot be assigned and reset; "
                f"conflicting_fields={conflicting_labels!r}"
            )
        if changed_fields or self.reset_fields:
            return self
        raise ValueError("InstanceSettingsPatch: expected a non-empty change")


class ChangeInstanceSettings(BaseModel):
    """Deterministic input for one instance settings replacement patch."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    patch: InstanceSettingsPatch
    message_id: MessageId
    occurred_at: OccurredAt
    caused_by: MessageId | None


class ChangeAlwaysAllow(BaseModel):
    """Add and remove single Always allow entries.

    The Instance applies both to the entries it holds when it decides, so a
    removal and an addition that start from the same page both stay.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    add: tuple[AlwaysAllowEntry, ...] = ()
    remove: tuple[AlwaysAllowEntry, ...] = ()
    message_id: MessageId
    occurred_at: OccurredAt
    caused_by: MessageId | None

    @model_validator(mode="after")
    def _require_change(self) -> Self:
        if not self.add and not self.remove:
            raise ValueError("ChangeAlwaysAllow: expected an entry to add or remove")
        return self


class SetInstanceSecretBinding(BaseModel):
    """Redacted result of an idempotent secret-backend set operation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SecretName
    binding_identity: SecretBindingId = Field(min_length=1)
    secret_revision: SecretRevision
    message_id: MessageId
    occurred_at: OccurredAt
    caused_by: MessageId | None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: SecretName) -> SecretName:
        return _validated_secret_name(value)

    @field_validator("secret_revision")
    @classmethod
    def _validate_revision(cls, value: SecretRevision) -> SecretRevision:
        return _validated_secret_revision(value)


class RemoveInstanceSecretBinding(BaseModel):
    """Deterministic request to remove an existing secret binding."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SecretName
    message_id: MessageId
    occurred_at: OccurredAt
    caused_by: MessageId | None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: SecretName) -> SecretName:
        return _validated_secret_name(value)


class InstanceSettingsFingerprint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    patch: InstanceSettingsPatch


class AlwaysAllowFingerprint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    add: tuple[AlwaysAllowEntry, ...]
    remove: tuple[AlwaysAllowEntry, ...]


class InstanceSecretBindingSetFingerprint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SecretName
    binding_identity: SecretBindingId = Field(min_length=1)
    secret_revision: SecretRevision


class InstanceSecretBindingRemoveFingerprint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SecretName


def project_instance_settings_fingerprint(
    change: ChangeInstanceSettings,
) -> InstanceSettingsFingerprint:
    return InstanceSettingsFingerprint(patch=change.patch)


def project_always_allow_fingerprint(
    change: ChangeAlwaysAllow,
) -> AlwaysAllowFingerprint:
    return AlwaysAllowFingerprint(add=change.add, remove=change.remove)


def project_instance_secret_set_fingerprint(
    change: SetInstanceSecretBinding,
) -> InstanceSecretBindingSetFingerprint:
    return InstanceSecretBindingSetFingerprint(
        name=change.name,
        secret_revision=change.secret_revision,
        binding_identity=change.binding_identity,
    )


def project_instance_secret_remove_fingerprint(
    change: RemoveInstanceSecretBinding,
) -> InstanceSecretBindingRemoveFingerprint:
    return InstanceSecretBindingRemoveFingerprint(name=change.name)


class InstanceSettingsChanged(BaseModel):
    """The only durable instance settings patch payload."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    patch: InstanceSettingsPatch


class InstanceSecretBindingSet(BaseModel):
    """A durable secret binding containing no secret-derived material."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SecretName
    binding_identity: SecretBindingId = Field(min_length=1)
    revision: SecretRevision

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: SecretName) -> SecretName:
        return _validated_secret_name(value)

    @field_validator("revision")
    @classmethod
    def _validate_revision(cls, value: SecretRevision) -> SecretRevision:
        return _validated_secret_revision(value)


class InstanceSecretBindingRemoved(BaseModel):
    """The durable removal of one secret name binding."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: SecretName

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: SecretName) -> SecretName:
        return _validated_secret_name(value)


def _validated_secret_name(value: SecretName) -> SecretName:
    normalized = str(value).strip()
    if normalized == "":
        raise ValueError("secret binding name must be non-empty")
    return SecretName(normalized)


def _validated_secret_revision(value: SecretRevision) -> SecretRevision:
    normalized = str(value).strip()
    if normalized == "":
        raise ValueError("secret binding revision must be non-empty")
    return SecretRevision(normalized)


def _canonical_setting_fields(
    fields: tuple[InstanceSettingField, ...],
) -> tuple[InstanceSettingField, ...]:
    return tuple(sorted(set(fields), key=lambda item: item.value))


def _canonical_model_settings[Model: InstanceModelSettings](
    models: tuple[Model, ...],
) -> tuple[Model, ...]:
    model_ids = tuple(model.model_id for model in models)
    if len(model_ids) != len(frozenset(model_ids)):
        raise ValueError(
            "instance model settings require unique model_id values; "
            f"model_ids={model_ids!r}"
        )
    return tuple(sorted(models, key=lambda model: model.model_id))


__all__ = [
    "CHANGE_INSTANCE_SETTINGS_NAME",
    "INSTANCE_SECRET_BINDING_REMOVED_NAME",
    "INSTANCE_SECRET_BINDING_SET_NAME",
    "INSTANCE_SETTINGS_CHANGED_NAME",
    "REMOVE_INSTANCE_SECRET_BINDING_NAME",
    "SET_INSTANCE_SECRET_BINDING_NAME",
    "ChangeInstanceSettings",
    "InstanceModelRecord",
    "InstanceModelSettings",
    "InstanceRetrySettings",
    "InstanceSecretBinding",
    "InstanceSecretBindingRemoveFingerprint",
    "InstanceSecretBindingRemoved",
    "InstanceSecretBindingSet",
    "InstanceSecretBindingSetFingerprint",
    "InstanceSettingField",
    "InstanceSettingsChanged",
    "InstanceSettingsFingerprint",
    "InstanceSettingsPatch",
    "InstanceSettingsState",
    "RemoveInstanceSecretBinding",
    "SetInstanceSecretBinding",
    "project_instance_secret_remove_fingerprint",
    "project_instance_secret_set_fingerprint",
    "project_instance_settings_fingerprint",
]
