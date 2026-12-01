from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import (
    MessageDefinition,
    MessageScope,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.ownership import PluginBinding
from perdura.kernel.instance.plugin_commands import (
    EMIT_REGISTERED_INSTANCE_PLUGIN_MESSAGE,
    EmitRegisteredInstancePluginMessage,
)
from perdura.kernel.instance.plugin_definitions import (
    InstancePluginCommandDependencies,
    instance_plugin_command_definitions,
    instance_plugin_message_definitions,
)
from perdura.kernel.instance.plugin_messages import INSTANCE_PLUGIN_PAYLOADS
from perdura.kernel.instance.plugins import InstancePluginState
from perdura.kernel.messaging.command import Command, CommandDefinitionRegistry
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import (
    CommandId,
    MessageId,
    OccurredAt,
    PluginName,
    PluginVersion,
    SchemaVersion,
)
from pydantic import BaseModel, ConfigDict


class _Payload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    value: int


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def _definition() -> MessageDefinition:
    return MessageDefinition(
        name=parse_message_name("plugin.memory.note"),
        scope=MessageScope.INSTANCE,
        payload=_Payload,
        schema_version=SchemaVersion(1),
        reducer=_reduce,
    )


def _select_state(state: BaseModel) -> InstancePluginState:
    return state if isinstance(state, InstancePluginState) else InstancePluginState()


def _validate_package(record: ResourceRecord, state: BaseModel) -> bool:
    del record, state
    return True


def _dependencies() -> InstancePluginCommandDependencies:
    registry = MessageDefinitionRegistry()
    registry.register(_definition())
    registry.close()
    effective, _installer = compose_effective_message_definition_registry(registry)
    return InstancePluginCommandDependencies(
        state_selector=_select_state,
        package_validator=_validate_package,
        message_definitions=effective,
    )


def _bound_state() -> InstancePluginState:
    return InstancePluginState(
        bindings=(
            PluginBinding(
                name=PluginName("memory"),
                version=PluginVersion("1.0.0"),
                content_digest="a" * 64,
                binding_message_id=MessageId("bound-memory"),
            ),
        )
    )


def test_instance_plugin_message_catalog_is_complete_and_internal() -> None:
    definitions = instance_plugin_message_definitions(_reduce)

    assert tuple(definition.name for definition in definitions) == tuple(
        name for name, _payload in INSTANCE_PLUGIN_PAYLOADS
    )
    assert {str(definition.name) for definition in definitions}.issuperset(
        {"instance.plugin_activated", "instance.plugin_activation_failed"}
    )
    assert all(definition.scope is MessageScope.INSTANCE for definition in definitions)
    assert all(not hasattr(definition, "transform") for definition in definitions)


def test_instance_plugin_command_catalog_closes() -> None:
    registry = CommandDefinitionRegistry()
    definitions = instance_plugin_command_definitions(_dependencies())
    for definition in definitions:
        registry.register(definition)
    registry.close()

    assert {str(definition.name) for definition in definitions}.issuperset(
        {"instance.activate_plugin", "instance.fail_plugin_activation"}
    )


def test_emit_registered_instance_message_uses_separate_owner_and_message_names() -> (
    None
):
    registry = CommandDefinitionRegistry()
    for definition in instance_plugin_command_definitions(_dependencies()):
        registry.register(definition)
    registry.close()
    command = Command(
        command_id=CommandId("emit-instance-1"),
        name=EMIT_REGISTERED_INSTANCE_PLUGIN_MESSAGE,
        data=EmitRegisteredInstancePluginMessage(
            owner_name=PluginName("memory"),
            message_name=parse_message_name("plugin.memory.note"),
            schema_version=SchemaVersion(1),
            payload={"value": 7},
            message_id=MessageId("instance-message-1"),
            occurred_at=OccurredAt(2.0),
        ),
    )

    emitted = registry.decide(command, _bound_state())

    assert len(emitted) == 1
    assert emitted[0].meta.name == parse_message_name("plugin.memory.note")
    assert emitted[0].data == _Payload(value=7)
