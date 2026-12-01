from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.kernel.messaging.command import CommandDefinitionRegistry
from perdura.kernel.resource.definitions import (
    ResourceCommandDependencies,
    resource_command_definitions,
    resource_message_definitions,
)
from perdura.kernel.resource.messages import (
    INSTANCE_RESOURCE_REGISTERED,
    INSTANCE_RESOURCE_REMOVED,
    resource_registered_name,
    resource_removed_name,
)
from perdura.kernel.resource.models import (
    ResourceRecord,
    ResourceScope,
    ResourceState,
)
from pydantic import BaseModel


def _select_state(state: BaseModel, scope: ResourceScope) -> ResourceState:
    del state
    return ResourceState(scope=scope)


def _verify_integrity(record: ResourceRecord, state: BaseModel) -> bool:
    del record, state
    return True


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def test_resource_definitions_use_one_payload_and_exact_scope() -> None:
    definitions = (
        *resource_message_definitions(ResourceScope.INSTANCE, _reduce),
        *resource_message_definitions(ResourceScope.CONTEXT, _reduce),
    )

    assert tuple((definition.name, definition.scope) for definition in definitions) == (
        (INSTANCE_RESOURCE_REGISTERED, MessageScope.INSTANCE),
        (INSTANCE_RESOURCE_REMOVED, MessageScope.INSTANCE),
        (resource_registered_name(ResourceScope.CONTEXT), MessageScope.CONTEXT),
        (resource_removed_name(ResourceScope.CONTEXT), MessageScope.CONTEXT),
    )
    # Resource registration is an internal state event in every scope; it never
    # projects an agent-visible message, so every definition has no transform.
    assert all(not hasattr(definition, "transform") for definition in definitions)


def test_resource_command_definitions_close_for_exact_actor_scopes() -> None:
    dependencies = ResourceCommandDependencies(
        state_selector=_select_state,
        integrity_validator=_verify_integrity,
    )
    definitions = tuple(
        definition
        for scope in (ResourceScope.INSTANCE, ResourceScope.CONTEXT)
        for definition in resource_command_definitions(scope, dependencies)
    )
    registry = CommandDefinitionRegistry()
    for definition in definitions:
        registry.register(definition)
    registry.close()

    assert len(definitions) == 4
