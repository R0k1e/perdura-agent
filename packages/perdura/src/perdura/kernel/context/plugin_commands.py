"""Native Plugin declarations with explicit inheritance release and masking."""

from typing import Self

from perdura.abi.notice.message import (
    MessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.context.models import (
    ContextPluginConfiguration,
)
from perdura.kernel.context.security_commands import (
    ContextSecretChanged,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

CONTEXT_PLUGIN_RELEASED = parse_message_name("context.plugin_released")
CONTEXT_PLUGIN_DISABLED = parse_message_name("context.plugin_disabled")
CONTEXT_PLUGIN_CONFIGURED = parse_message_name("context.plugin_configured")
CONTEXT_BUILTIN_PLUGINS_UPGRADED = parse_message_name(
    "context.builtin_plugins_upgraded"
)
CONTEXT_PLUGIN_CONFIGURATION_RELEASED = parse_message_name(
    "context.plugin_configuration_released"
)


class ContextPluginEdit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    expected_revision: int = Field(ge=0)


class ContextPluginBound(ContextPluginEdit):
    binding: PluginBinding


class ContextPluginReleased(ContextPluginEdit):
    name: PluginName


class ContextPluginDisabled(ContextPluginEdit):
    name: PluginName


class ContextPluginConfigured(ContextPluginEdit):
    configuration: ContextPluginConfiguration
    secret_changes: tuple[ContextSecretChanged, ...] = ()


class ContextPluginConfigurationReleased(ContextPluginEdit):
    name: PluginName


class ContextBuiltinPluginUpgrade(BaseModel):
    """One explicitly selected exact replacement and revalidated configuration.

    `refusal` is why the new content does not accept the saved configuration.
    It then stays stored for the content it was saved for and is not in effect.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    old_binding: PluginBinding
    new_binding: PluginBinding
    configuration: ContextPluginConfiguration | None = None
    refusal: str | None = None


class RunBuiltinReplacement(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    old_binding: PluginBinding
    new_binding: PluginBinding


class RunBuiltinPluginUpgrade(BaseModel):
    """The Builtins one unfinished Run uses from the running release on.

    The Run keeps its other Plugins at the exact packages it was admitted with.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: RunId
    upgrades: tuple[RunBuiltinReplacement, ...] = ()
    releases: tuple[PluginBinding, ...] = ()

    @model_validator(mode="after")
    def _require_a_change(self) -> Self:
        if not (self.upgrades or self.releases):
            raise ValueError("Run Builtin upgrade changes no binding")
        return self


class InferenceBuiltinPluginUpgrade(BaseModel):
    """The Builtins the unfinished Inference uses from the running release on.

    It keeps its other Plugins at the exact packages it was admitted with.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    inference_id: OperationId
    upgrades: tuple[RunBuiltinReplacement, ...] = ()
    releases: tuple[PluginBinding, ...] = ()

    @model_validator(mode="after")
    def _require_a_change(self) -> Self:
        if not (self.upgrades or self.releases):
            raise ValueError("Inference Builtin upgrade changes no binding")
        return self


class ContextBuiltinPluginsUpgraded(ContextPluginEdit):
    expected_log_position: int = Field(ge=0)
    upgrades: tuple[ContextBuiltinPluginUpgrade, ...] = ()
    # Local bindings nothing in the running Host answers: a Builtin it no
    # longer ships or a Catalog package it refuses. Each is released with its
    # configuration.
    releases: tuple[PluginBinding, ...] = ()
    inherited_configurations: tuple[ContextPluginConfiguration, ...] = ()
    runs: tuple[RunBuiltinPluginUpgrade, ...] = ()
    inference: InferenceBuiltinPluginUpgrade | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def changes_declarations(self) -> bool:
        return bool(self.upgrades or self.releases or self.inherited_configurations)

    @model_validator(mode="after")
    def _require_a_change(self) -> Self:
        if not (self.changes_declarations or self.runs or self.inference):
            raise ValueError("Builtin Plugin upgrade changes no binding")
        return self


class UpgradeContextBuiltinPlugins(ContextBuiltinPluginsUpgraded):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class BindContextPlugin(ContextPluginBound):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ReleaseContextPlugin(ContextPluginReleased):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class DisableContextPlugin(ContextPluginDisabled):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource


class ConfigureContextPlugin(ContextPluginConfigured):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource
    lifecycle_operation_id: OperationId | None = None
    lifecycle_session_id: str | None = None

    @model_validator(mode="after")
    def _require_lifecycle_pair(self):
        if (self.lifecycle_operation_id is None) != (self.lifecycle_session_id is None):
            raise ValueError(
                "IM setup continuation requires both lifecycle operation and session"
            )
        if (
            self.lifecycle_session_id is not None
            and not self.lifecycle_session_id.strip()
        ):
            raise ValueError("IM setup continuation session identity is empty")
        return self


class ReleaseContextPluginConfiguration(ContextPluginConfigurationReleased):
    message_id: MessageId
    occurred_at: OccurredAt
    source: MessageSource
