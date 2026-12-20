"""Pure Instance Plugin Catalog and binding Commands."""

from __future__ import annotations

from typing import Annotated

from perdura.abi.notice.message import (
    ExternalProtocolData,
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.activation_diagnostics import PluginActivationDiagnostic
from perdura.abi.plugin.credential_admission import MessagingCredentialAdmission
from perdura.abi.plugin.manifest import PluginManifest
from perdura.kernel.instance.plugin_messages import (
    INSTANCE_PLUGIN_ACTIVATED,
    INSTANCE_PLUGIN_ACTIVATION_FAILED,
    INSTANCE_PLUGIN_ADMITTED,
    INSTANCE_PLUGIN_BOUND,
    INSTANCE_PLUGIN_CONFIGURED,
    INSTANCE_PLUGIN_REMOVED,
    INSTANCE_PLUGIN_SELECTED,
    INSTANCE_PLUGIN_UNBOUND,
    InstancePluginActivated,
    InstancePluginActivationFailed,
    InstancePluginAdmitted,
    InstancePluginBound,
    InstancePluginConfigured,
    InstancePluginRemoved,
    InstancePluginSelected,
    InstancePluginUnbound,
    RetainedPluginConfiguration,
    reduce_instance_plugin_message,
)
from perdura.kernel.instance.plugins import (
    InstancePluginSelectionSlot,
    InstancePluginState,
)
from perdura.kernel.plugin_activation import (
    PluginActivationPhase,
    PluginActivationTarget,
)
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from perdura.kernel.resource.messages import (
    INSTANCE_RESOURCE_REGISTERED,
    INSTANCE_RESOURCE_REMOVED,
    ResourceRegistered,
    ResourceRemoved,
)
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    PluginContentDigest,
    PluginName,
    PluginVersion,
    RuntimeComponentId,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict, JsonValue, field_validator

ADMIT_INSTANCE_PLUGIN = CommandName("instance.admit_plugin")
REMOVE_INSTANCE_PLUGIN = CommandName("instance.remove_plugin")
BIND_INSTANCE_PLUGIN = CommandName("instance.bind_plugin")
UNBIND_INSTANCE_PLUGIN = CommandName("instance.unbind_plugin")
CONFIGURE_INSTANCE_PLUGIN = CommandName("instance.configure_plugin")
SELECT_INSTANCE_PLUGIN = CommandName("instance.select_plugin")
EMIT_REGISTERED_INSTANCE_PLUGIN_MESSAGE = CommandName("plugin.emit_registered_message")
ACTIVATE_INSTANCE_PLUGIN = CommandName("instance.activate_plugin")
FAIL_INSTANCE_PLUGIN_ACTIVATION = CommandName("instance.fail_plugin_activation")


class AdmitInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    package: ResourceRecord
    manifest: PluginManifest
    message_id: MessageId
    resource_message_id: MessageId
    occurred_at: OccurredAt
    # Retained admission provenance; the Catalog is shared across Jobs.
    admitted_for: ContextId | None


class RemoveInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    version: PluginVersion
    message_id: MessageId
    resource_message_id: MessageId
    occurred_at: OccurredAt


class BindInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    version: PluginVersion
    content_digest: PluginContentDigest
    # Only a release that changes a Builtin carries its configuration over.
    configuration: RetainedPluginConfiguration | None = None
    message_id: MessageId
    occurred_at: OccurredAt


class UnbindInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    message_id: MessageId
    occurred_at: OccurredAt


class ConfigureInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    config: ValidatedPluginConfig
    credential_admissions: tuple[MessagingCredentialAdmission, ...] = ()
    message_id: MessageId
    occurred_at: OccurredAt


class SelectInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    slot: InstancePluginSelectionSlot
    name: PluginName
    message_id: MessageId
    occurred_at: OccurredAt


class EmitRegisteredInstancePluginMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    owner_name: PluginName
    message_name: MessageName
    schema_version: SchemaVersion
    payload: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="registered-instance-plugin-message-payload"),
    ]
    message_id: MessageId
    occurred_at: OccurredAt

    @field_validator("payload")
    @classmethod
    def _validate_payload(cls, value: JsonValue) -> JsonValue:
        if not isinstance(value, dict):
            raise ValueError(
                "EmitRegisteredInstancePluginMessage.payload must be a JSON object"
            )
        return value


class ActivateInstancePlugin(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    name: PluginName
    target: PluginActivationTarget
    message_id: MessageId
    occurred_at: OccurredAt


class FailInstancePluginActivation(ActivateInstancePlugin):
    diagnostic: PluginActivationDiagnostic


def emit_registered_instance_plugin_message(
    command: EmitRegisteredInstancePluginMessage, payload: BaseModel
) -> Message:
    return _message(
        command.message_name, command.message_id, command.occurred_at, payload
    )


def decide_admit_instance_plugin(
    command: AdmitInstancePlugin,
    state: InstancePluginState,
    *,
    package_integrity_verified: bool,
) -> tuple[Message, ...]:
    if not package_integrity_verified:
        raise ValueError(
            "instance.admit_plugin requires verified package bytes; "
            f"package_id={command.package.resource_id!r}"
        )
    plugin_messages = _validated_transition(
        state,
        _message(
            INSTANCE_PLUGIN_ADMITTED,
            command.message_id,
            command.occurred_at,
            InstancePluginAdmitted(
                name=command.name,
                version=command.version,
                content_digest=command.content_digest,
                package_id=command.package.resource_id,
                manifest=command.manifest.model_dump(mode="json", by_alias=True),
                admitted_for=command.admitted_for,
            ),
        ),
    )
    if not plugin_messages:
        return ()
    resource_message = _message(
        INSTANCE_RESOURCE_REGISTERED,
        command.resource_message_id,
        command.occurred_at,
        ResourceRegistered.model_validate(command.package.model_dump(mode="python")),
    )
    return (resource_message, *plugin_messages)


def decide_remove_instance_plugin(
    command: RemoveInstancePlugin, state: InstancePluginState
) -> tuple[Message, ...]:
    package = state.package(command.name, command.version) or state.refused_package(
        command.name, command.version
    )
    if package is None:
        raise ValueError(
            "Plugin Catalog removal target is absent; "
            f"name={command.name!r} version={command.version!r}"
        )
    plugin_messages = _validated_transition(
        state,
        _message(
            INSTANCE_PLUGIN_REMOVED,
            command.message_id,
            command.occurred_at,
            InstancePluginRemoved(name=command.name, version=command.version),
        ),
    )
    if not plugin_messages:
        return ()
    resource_message = _message(
        INSTANCE_RESOURCE_REMOVED,
        command.resource_message_id,
        command.occurred_at,
        ResourceRemoved(resource_id=package.package_id),
    )
    return (*plugin_messages, resource_message)


def decide_bind_instance_plugin(
    command: BindInstancePlugin, state: InstancePluginState
) -> tuple[Message, ...]:
    if command.configuration is not None:
        _require_builtin_replacement(command, state)
    return _validated_transition(
        state,
        _message(
            INSTANCE_PLUGIN_BOUND,
            command.message_id,
            command.occurred_at,
            InstancePluginBound(
                name=command.name,
                version=command.version,
                content_digest=command.content_digest,
                configuration=command.configuration,
            ),
        ),
    )


def _require_builtin_replacement(
    command: BindInstancePlugin, state: InstancePluginState
) -> None:
    """Only one Builtin release may hand its configuration to the next one."""

    previous = state.binding(command.name)
    if previous is None or any(
        state.holds_package(command.name, version)
        for version in (previous.version, command.version)
    ):
        raise ValueError(
            "instance.bind_plugin keeps a configuration only between two contents "
            f"of one Builtin; name={command.name!r} version={command.version!r}"
        )


def decide_unbind_instance_plugin(
    command: UnbindInstancePlugin, state: InstancePluginState
) -> tuple[Message, ...]:
    return _validated_transition(
        state,
        _message(
            INSTANCE_PLUGIN_UNBOUND,
            command.message_id,
            command.occurred_at,
            InstancePluginUnbound(name=command.name),
        ),
    )


def decide_configure_instance_plugin(
    command: ConfigureInstancePlugin, state: InstancePluginState
) -> tuple[Message, ...]:
    return _validated_transition(
        state,
        _message(
            INSTANCE_PLUGIN_CONFIGURED,
            command.message_id,
            command.occurred_at,
            InstancePluginConfigured(
                name=command.name,
                config=command.config,
                credential_admissions=command.credential_admissions,
            ),
        ),
    )


def decide_select_instance_plugin(
    command: SelectInstancePlugin, state: InstancePluginState
) -> tuple[Message, ...]:
    return _validated_transition(
        state,
        _message(
            INSTANCE_PLUGIN_SELECTED,
            command.message_id,
            command.occurred_at,
            InstancePluginSelected(slot=command.slot, name=command.name),
        ),
    )


def decide_activate_instance_plugin(
    command: ActivateInstancePlugin,
    state: InstancePluginState,
) -> tuple[Message, ...]:
    _require_current_target(
        command.name, command.target, state.activation_target(command.name)
    )
    current = state.activation(command.name)
    if (
        current is not None
        and current.target == command.target
        and current.phase is PluginActivationPhase.ACTIVE
    ):
        return ()
    return (
        _message(
            INSTANCE_PLUGIN_ACTIVATED,
            command.message_id,
            command.occurred_at,
            InstancePluginActivated(name=command.name, target=command.target),
        ),
    )


def decide_fail_instance_plugin_activation(
    command: FailInstancePluginActivation,
    state: InstancePluginState,
) -> tuple[Message, ...]:
    _require_current_target(
        command.name, command.target, state.activation_target(command.name)
    )
    current = state.activation(command.name)
    if (
        current is not None
        and current.target == command.target
        and current.phase is PluginActivationPhase.FAILED
        and current.diagnostic == command.diagnostic
    ):
        return ()
    return (
        _message(
            INSTANCE_PLUGIN_ACTIVATION_FAILED,
            command.message_id,
            command.occurred_at,
            InstancePluginActivationFailed(
                name=command.name, target=command.target, diagnostic=command.diagnostic
            ),
        ),
    )


def _require_current_target(
    name: PluginName,
    requested: PluginActivationTarget,
    current: PluginActivationTarget | None,
) -> None:
    if current != requested:
        raise ValueError(
            "instance.plugin_commands: stale activation target; "
            f"name={name!r} expected={current!r} actual={requested!r}"
        )


def _validated_transition(
    state: InstancePluginState, message: Message
) -> tuple[Message, ...]:
    reduced = reduce_instance_plugin_message(state, message)
    if reduced == state:
        return ()
    return (message,)


def _message(
    name: MessageName,
    message_id: MessageId,
    occurred_at: OccurredAt,
    data: BaseModel,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:backend:plugins"),
            ),
            at=occurred_at,
        ),
        data=data,
    )


__all__ = [
    "ACTIVATE_INSTANCE_PLUGIN",
    "ADMIT_INSTANCE_PLUGIN",
    "BIND_INSTANCE_PLUGIN",
    "CONFIGURE_INSTANCE_PLUGIN",
    "EMIT_REGISTERED_INSTANCE_PLUGIN_MESSAGE",
    "FAIL_INSTANCE_PLUGIN_ACTIVATION",
    "REMOVE_INSTANCE_PLUGIN",
    "SELECT_INSTANCE_PLUGIN",
    "UNBIND_INSTANCE_PLUGIN",
    "ActivateInstancePlugin",
    "AdmitInstancePlugin",
    "BindInstancePlugin",
    "ConfigureInstancePlugin",
    "EmitRegisteredInstancePluginMessage",
    "FailInstancePluginActivation",
    "RemoveInstancePlugin",
    "SelectInstancePlugin",
    "UnbindInstancePlugin",
    "decide_activate_instance_plugin",
    "decide_admit_instance_plugin",
    "decide_bind_instance_plugin",
    "decide_configure_instance_plugin",
    "decide_fail_instance_plugin_activation",
    "decide_remove_instance_plugin",
    "decide_select_instance_plugin",
    "decide_unbind_instance_plugin",
    "emit_registered_instance_plugin_message",
]
