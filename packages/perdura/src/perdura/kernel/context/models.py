"""Typed local declarations shared by Contexts at every depth."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Self

from perdura.abi.context import (
    ContextControlAction,
    ContextLifecycle,
    ContextTitleSource,
)
from perdura.abi.context_resources import ContextResourceGrant
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.plugin.credential_admission import MessagingCredentialAdmission
from perdura.abi.plugin.ownership import PluginBinding
from perdura.abi.plugin.permission import PermissionConfiguration
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.initial_skill import InitialRunSkill
from perdura.kernel.core_plugins import CORE_PLUGINS
from perdura.kernel.instance.settings_models import InstanceSecretBinding
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RunId,
    SecretName,
)
from perdura.primitive.identity_span import IdentitySpan
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

INITIAL_PERMISSION_GOAL_EPOCH = 0
_RETIRED_GOAL_KEYS = frozenset({"goal", "goal_signature", "goal_outcome"})


class ContextPluginConfiguration(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    config: ValidatedPluginConfig
    credential_admissions: tuple[MessagingCredentialAdmission, ...] = ()
    configuration_message_id: MessageId


class ContextDeclarations(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    settings: ExecutionSettings = ExecutionSettings()
    plugin_bindings: tuple[PluginBinding, ...] = ()
    plugin_configurations: tuple[ContextPluginConfiguration, ...] = ()
    disabled_plugins: tuple[PluginName, ...] = ()
    secret_bindings: tuple[InstanceSecretBinding, ...] = ()
    disabled_secrets: tuple[SecretName, ...] = ()
    permissions: PermissionConfiguration = PermissionConfiguration()
    resource_grants: tuple[ContextResourceGrant, ...] = ()

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> ContextDeclarations | None:
        admitted = cls.model_construct(set(fields), **fields)
        try:
            admitted._validate_declarations()
        except ValueError:
            return None
        return admitted

    @model_validator(mode="after")
    def _require_unambiguous_declarations(self) -> Self:
        self._validate_declarations()
        return self

    def _validate_declarations(self) -> None:
        grant_keys = tuple(
            (
                item.resource,
                item.export_id,
                item.audience,
                item.grantee_context_id,
                item.extent,
            )
            for item in self.resource_grants
        )
        if len(grant_keys) != len(frozenset(grant_keys)):
            raise ValueError(
                "Context resource grants require unique resource and audience selectors"
            )
        names = tuple(item.name for item in self.plugin_configurations)
        if len(names) != len(frozenset(names)):
            raise ValueError("Context Plugin configuration names must be unique")
        for label, bound, disabled in (
            (
                "Plugin",
                tuple(item.name for item in self.plugin_bindings),
                self.disabled_plugins,
            ),
            (
                "Secret",
                tuple(item.name for item in self.secret_bindings),
                self.disabled_secrets,
            ),
        ):
            if len(bound) != len(frozenset(bound)):
                raise ValueError(
                    f"ContextDeclarations requires unique {label} bindings"
                )
            if len(disabled) != len(frozenset(disabled)):
                raise ValueError(
                    f"ContextDeclarations requires unique {label} disablements"
                )
            if frozenset(bound) & frozenset(disabled):
                raise ValueError(
                    f"ContextDeclarations: {label} is both bound and disabled"
                )


class ContextMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    parent_context_id: ContextId | None
    # Recorded at creation from the creator's statement; every role, Personal
    # and workspace reading reads it, never the Context's depth.
    layer: AgentRole
    # A name for people, never prompt input. None until a person names the
    # Context or its first Run's naming inference proposes one; until then
    # surfaces show the clipped instructions (`context_display_title`).
    title: str | None = Field(default=None, min_length=1)
    title_source: ContextTitleSource = ContextTitleSource.UNKNOWN
    # Who this Agent is and what it is responsible for: written by its
    # creator, revised only by the creator, never settled.
    instructions: str
    permission_goal_epoch: int = Field(default=INITIAL_PERMISSION_GOAL_EPOCH, ge=0)
    # A person's refusal answers the work that asked. A request posted up to
    # here belongs to ended work, so asking for the same thing again is allowed.
    refusals_ended_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    paused: bool = False
    control_revision: int = Field(default=0, ge=0)
    # The latest cancel remains visible after later pause or resume controls.
    last_cancel_revision: int = Field(
        default=0, ge=0, exclude_if=lambda value: value == 0
    )
    control_action: ContextControlAction | None = None
    control_execution_id: RunId | None = None
    control_inference_id: OperationId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    control_message_id: MessageId | None = None
    control_occurred_at: OccurredAt | None = None
    lifecycle: ContextLifecycle = ContextLifecycle.OPEN
    revision: int = Field(default=0, ge=0)
    responsible_endpoint_id: EndpointId | None = None
    creation_requires_activation: bool = False
    creation_message_id: MessageId | None = None
    creation_occurred_at: OccurredAt | None = None
    creation_skills: tuple[InitialRunSkill, ...] = ()
    opened_message_id: MessageId | None = None
    provisioning_message_id: MessageId | None = None

    @model_validator(mode="before")
    @classmethod
    def _read_retired_goal(cls, data: object) -> object:
        # Metadata written while a Context had a goal names its text `goal`
        # and carries a goal signature and outcome. The text is the
        # instructions; the signature and outcome no longer apply.
        if not isinstance(data, dict) or not _RETIRED_GOAL_KEYS & data.keys():
            return data
        recorded = dict(data)
        current = {
            key: value
            for key, value in recorded.items()
            if key not in _RETIRED_GOAL_KEYS
        }
        if "goal" in recorded and "instructions" not in recorded:
            current["instructions"] = recorded["goal"]
        return current

    @field_validator("title")
    @classmethod
    def _require_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("Context title must be nonempty")
        return normalized

    @model_validator(mode="after")
    def _refuse_self_parent(self) -> Self:
        if self.parent_context_id == self.context_id:
            raise ValueError("Context cannot be its own parent")
        if self.title is None and self.title_source is not ContextTitleSource.UNKNOWN:
            raise ValueError("An untitled Context has no title source")
        if (
            self.control_execution_id is not None
            and self.control_inference_id is not None
        ):
            raise ValueError("Context control names one execution identity")
        return self


class ContextRecord(ContextMetadata):
    declarations: ContextDeclarations = ContextDeclarations()

    @classmethod
    def admit_change(
        cls,
        *,
        previous: BaseModel,
        candidate: BaseModel,
        fields: Mapping[str, object],
        spans: Mapping[str, IdentitySpan],
    ) -> ContextRecord | None:
        if any(
            fields[name] is not getattr(previous, name)
            for name in cls.model_fields.keys() - {"declarations", "revision"}
        ):
            return None
        return cls.model_construct(set(fields), **fields)


class ContextDefinitionPin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest

    @classmethod
    def from_binding(cls, binding: PluginBinding) -> Self:
        return cls(
            name=binding.name,
            version=binding.version,
            content_digest=binding.content_digest,
        )


def retain_definition_pins(
    existing: tuple[ContextDefinitionPin, ...], bindings: Iterable[PluginBinding]
) -> tuple[ContextDefinitionPin, ...]:
    """Add the pins of `bindings`; a core plugin is Host code and has none."""

    pins = set(existing)
    pins.update(
        ContextDefinitionPin.from_binding(binding)
        for binding in bindings
        if binding.name not in CORE_PLUGINS
    )
    return tuple(
        sorted(
            pins,
            key=lambda pin: (str(pin.name), str(pin.version), str(pin.content_digest)),
        )
    )
