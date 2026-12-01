"""Definition factories for the instance Plugin aggregate."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.kernel.instance.plugin_commands import (
    ACTIVATE_INSTANCE_PLUGIN,
    ADMIT_INSTANCE_PLUGIN,
    BIND_INSTANCE_PLUGIN,
    CONFIGURE_INSTANCE_PLUGIN,
    EMIT_REGISTERED_INSTANCE_PLUGIN_MESSAGE,
    FAIL_INSTANCE_PLUGIN_ACTIVATION,
    REMOVE_INSTANCE_PLUGIN,
    SELECT_INSTANCE_PLUGIN,
    UNBIND_INSTANCE_PLUGIN,
    ActivateInstancePlugin,
    AdmitInstancePlugin,
    BindInstancePlugin,
    ConfigureInstancePlugin,
    EmitRegisteredInstancePluginMessage,
    FailInstancePluginActivation,
    RemoveInstancePlugin,
    SelectInstancePlugin,
    UnbindInstancePlugin,
    decide_activate_instance_plugin,
    decide_admit_instance_plugin,
    decide_bind_instance_plugin,
    decide_configure_instance_plugin,
    decide_fail_instance_plugin_activation,
    decide_remove_instance_plugin,
    decide_select_instance_plugin,
    decide_unbind_instance_plugin,
    emit_registered_instance_plugin_message,
)
from perdura.kernel.instance.plugin_messages import (
    INSTANCE_PLUGIN_ACTIVATED,
    INSTANCE_PLUGIN_ACTIVATION_FAILED,
    INSTANCE_PLUGIN_ADMITTED,
    INSTANCE_PLUGIN_BOUND,
    INSTANCE_PLUGIN_CONFIGURED,
    INSTANCE_PLUGIN_PAYLOADS,
    INSTANCE_PLUGIN_REMOVED,
    INSTANCE_PLUGIN_SELECTED,
    INSTANCE_PLUGIN_UNBOUND,
)
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.resource.messages import (
    INSTANCE_RESOURCE_REGISTERED,
    INSTANCE_RESOURCE_REMOVED,
)
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel


class InstancePluginStateSelector(Protocol):
    def __call__(self, state: BaseModel) -> InstancePluginState: ...


class InstancePackageIntegrityValidator(Protocol):
    def __call__(self, record: ResourceRecord, state: BaseModel) -> bool: ...


class InstancePluginMessageReducer(Protocol):
    def __call__(self, state: BaseModel, message: Message) -> BaseModel: ...


@dataclass(frozen=True)
class InstancePluginCommandDependencies:
    state_selector: InstancePluginStateSelector
    package_validator: InstancePackageIntegrityValidator
    message_definitions: EffectiveMessageDefinitionRegistry


@dataclass(frozen=True)
class _Authorizer:
    state_selector: InstancePluginStateSelector

    def __call__(self, data: BaseModel, state: BaseModel) -> bool:
        del data
        self.state_selector(state)
        return True


@dataclass(frozen=True)
class _Decision:
    input_model: type[BaseModel]
    dependencies: InstancePluginCommandDependencies

    def __call__(self, data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        command = require_closed_frozen_model_instance(
            data,
            model_type=self.input_model,
            location=(
                f"plugin_definitions.decision model={self.input_model.__qualname__}"
            ),
        )
        selected = self.dependencies.state_selector(state)
        if isinstance(command, AdmitInstancePlugin):
            return decide_admit_instance_plugin(
                command,
                selected,
                package_integrity_verified=self.dependencies.package_validator(
                    command.package,
                    state,
                ),
            )
        if isinstance(command, FailInstancePluginActivation):
            return decide_fail_instance_plugin_activation(command, selected)
        if isinstance(command, ActivateInstancePlugin):
            return decide_activate_instance_plugin(command, selected)
        if isinstance(command, RemoveInstancePlugin):
            return decide_remove_instance_plugin(command, selected)
        if isinstance(command, BindInstancePlugin):
            return decide_bind_instance_plugin(command, selected)
        if isinstance(command, UnbindInstancePlugin):
            return decide_unbind_instance_plugin(command, selected)
        if isinstance(command, ConfigureInstancePlugin):
            return decide_configure_instance_plugin(command, selected)
        if isinstance(command, SelectInstancePlugin):
            return decide_select_instance_plugin(command, selected)
        if isinstance(command, EmitRegisteredInstancePluginMessage):
            payload = _validated_registered_payload(
                command,
                state,
                dependencies=self.dependencies,
            )
            return (emit_registered_instance_plugin_message(command, payload),)
        raise ValueError(
            "plugin_definitions.decision: unregistered command model; "
            f"model={type(command).__qualname__}"
        )


@dataclass(frozen=True)
class _RegisteredInstancePluginEmissionPolicy:
    dependencies: InstancePluginCommandDependencies

    def __call__(
        self,
        data: BaseModel,
        state: BaseModel,
        message: Message,
    ) -> bool:
        command = require_closed_frozen_model_instance(
            data,
            model_type=EmitRegisteredInstancePluginMessage,
            location="instance.plugin_definitions.dynamic_emission.command",
        )
        payload = _validated_registered_payload(
            command,
            state,
            dependencies=self.dependencies,
        )
        return (
            message.meta.id == command.message_id
            and message.meta.name == command.message_name
            and message.meta.at == command.occurred_at
            and message.data == payload
        )


def _validated_registered_payload(
    command: EmitRegisteredInstancePluginMessage,
    state: BaseModel,
    *,
    dependencies: InstancePluginCommandDependencies,
) -> BaseModel:
    selected = dependencies.state_selector(state)
    if selected.binding(command.owner_name) is None:
        raise ValueError(
            "plugin.emit_registered_message requires a bound owning instance "
            f"Plugin; name={command.owner_name!r}"
        )
    definition = dependencies.message_definitions.resolve(
        command.message_name,
        command.schema_version,
    )
    if definition.scope is not MessageScope.INSTANCE:
        raise ValueError(
            "plugin.emit_registered_message requires an INSTANCE definition; "
            f"name={command.message_name!r} scope={definition.scope.value!r}"
        )
    if not str(definition.name).startswith(f"plugin.{command.owner_name}."):
        raise ValueError(
            "plugin.emit_registered_message definition namespace mismatch; "
            f"owner_name={command.owner_name!r} message_name={definition.name!r}"
        )
    return definition.decode_payload(
        command.payload,
        from_version=command.schema_version,
    )


def instance_plugin_message_definitions(
    reducer: InstancePluginMessageReducer,
) -> tuple[MessageDefinition, ...]:
    return tuple(
        MessageDefinition(
            name=name,
            scope=MessageScope.INSTANCE,
            payload=payload,
            schema_version=SchemaVersion(1),
            reducer=reducer,
        )
        for name, payload in INSTANCE_PLUGIN_PAYLOADS
    )


def instance_plugin_command_definitions(
    dependencies: InstancePluginCommandDependencies,
) -> tuple[CommandDefinition, ...]:
    specifications = (
        (
            ACTIVATE_INSTANCE_PLUGIN,
            ActivateInstancePlugin,
            (INSTANCE_PLUGIN_ACTIVATED,),
        ),
        (
            FAIL_INSTANCE_PLUGIN_ACTIVATION,
            FailInstancePluginActivation,
            (INSTANCE_PLUGIN_ACTIVATION_FAILED,),
        ),
        (
            ADMIT_INSTANCE_PLUGIN,
            AdmitInstancePlugin,
            (INSTANCE_RESOURCE_REGISTERED, INSTANCE_PLUGIN_ADMITTED),
        ),
        (
            REMOVE_INSTANCE_PLUGIN,
            RemoveInstancePlugin,
            (INSTANCE_PLUGIN_REMOVED, INSTANCE_RESOURCE_REMOVED),
        ),
        (
            BIND_INSTANCE_PLUGIN,
            BindInstancePlugin,
            (INSTANCE_PLUGIN_BOUND,),
        ),
        (
            UNBIND_INSTANCE_PLUGIN,
            UnbindInstancePlugin,
            (INSTANCE_PLUGIN_UNBOUND,),
        ),
        (
            CONFIGURE_INSTANCE_PLUGIN,
            ConfigureInstancePlugin,
            (INSTANCE_PLUGIN_CONFIGURED,),
        ),
        (
            SELECT_INSTANCE_PLUGIN,
            SelectInstancePlugin,
            (INSTANCE_PLUGIN_SELECTED,),
        ),
        (
            EMIT_REGISTERED_INSTANCE_PLUGIN_MESSAGE,
            EmitRegisteredInstancePluginMessage,
            (),
        ),
    )
    return tuple(
        CommandDefinition(
            name=name,
            actor_scope=ActorScope.INSTANCE,
            input_model=input_model,
            fingerprint_projector=default_fingerprint_projector(input_model),
            authorizer=_Authorizer(dependencies.state_selector),
            decision=_Decision(input_model, dependencies),
            emitted_message_names=emitted,
            dynamic_emitted_message_policy=(
                _RegisteredInstancePluginEmissionPolicy(dependencies)
                if input_model is EmitRegisteredInstancePluginMessage
                else None
            ),
        )
        for name, input_model, emitted in specifications
    )


__all__ = [
    "InstancePackageIntegrityValidator",
    "InstancePluginCommandDependencies",
    "InstancePluginMessageReducer",
    "InstancePluginStateSelector",
    "instance_plugin_command_definitions",
    "instance_plugin_message_definitions",
]
