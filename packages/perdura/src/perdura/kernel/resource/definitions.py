"""Resource registration definitions for root-owned aggregation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_definition import MessageDefinition, MessageScope
from perdura.kernel.messaging.command import (
    ActorScope,
    CommandDefinition,
    default_fingerprint_projector,
)
from perdura.kernel.resource.commands import (
    RegisterResource,
    RemoveResource,
    decide_register_resource,
    decide_remove_resource,
    register_resource_command_name,
    remove_resource_command_name,
)
from perdura.kernel.resource.messages import (
    ResourceRegistered,
    ResourceRemoved,
    resource_registered_name,
    resource_removed_name,
)
from perdura.kernel.resource.models import ResourceRecord, ResourceScope, ResourceState
from perdura.primitive.identities import SchemaVersion
from pydantic import BaseModel


class ResourceStateSelector(Protocol):
    def __call__(
        self,
        state: BaseModel,
        scope: ResourceScope,
    ) -> ResourceState: ...


class ResourceIntegrityValidator(Protocol):
    def __call__(self, record: ResourceRecord, state: BaseModel) -> bool: ...


class ResourceMessageReducer(Protocol):
    def __call__(self, state: BaseModel, message: Message) -> BaseModel: ...


@dataclass(frozen=True)
class ResourceCommandDependencies:
    state_selector: ResourceStateSelector
    integrity_validator: ResourceIntegrityValidator


@dataclass(frozen=True)
class _Authorizer:
    dependencies: ResourceCommandDependencies
    scope: ResourceScope

    def __call__(self, data: BaseModel, state: BaseModel) -> bool:
        del data
        selected = self.dependencies.state_selector(state, self.scope)
        return selected.scope is self.scope


@dataclass(frozen=True)
class _Decision:
    input_model: type[BaseModel]
    dependencies: ResourceCommandDependencies
    scope: ResourceScope

    def __call__(self, data: BaseModel, state: BaseModel) -> tuple[Message, ...]:
        command = require_closed_frozen_model_instance(
            data,
            model_type=self.input_model,
            location=(
                f"resource.definitions.decision model={self.input_model.__qualname__}"
            ),
        )
        selected = self.dependencies.state_selector(state, self.scope)
        if selected.scope is not self.scope:
            raise ValueError("Resource Command selected another owner's scope")
        if isinstance(command, RegisterResource):
            return decide_register_resource(
                command,
                selected,
                integrity_verified=self.dependencies.integrity_validator(
                    command.record, state
                ),
            )
        if isinstance(command, RemoveResource):
            return decide_remove_resource(command, selected)
        raise ValueError(
            "resource.definitions.decision: unregistered command model; "
            f"model={type(command).__qualname__}"
        )


def resource_message_definitions(
    scope: ResourceScope,
    reducer: ResourceMessageReducer,
) -> tuple[MessageDefinition, ...]:
    registered_name = resource_registered_name(scope)
    removed_name = resource_removed_name(scope)
    message_scope = MessageScope(scope.value)
    return (
        MessageDefinition(
            name=registered_name,
            scope=message_scope,
            payload=ResourceRegistered,
            schema_version=SchemaVersion(1),
            reducer=reducer,
        ),
        MessageDefinition(
            name=removed_name,
            scope=message_scope,
            payload=ResourceRemoved,
            schema_version=SchemaVersion(1),
            reducer=reducer,
        ),
    )


def resource_command_definitions(
    scope: ResourceScope,
    dependencies: ResourceCommandDependencies,
) -> tuple[CommandDefinition, ...]:
    specifications = (
        (
            register_resource_command_name(scope),
            RegisterResource,
            resource_registered_name(scope),
        ),
        (
            remove_resource_command_name(scope),
            RemoveResource,
            resource_removed_name(scope),
        ),
    )
    return tuple(
        CommandDefinition(
            name=name,
            actor_scope=ActorScope(scope.value),
            input_model=input_model,
            fingerprint_projector=default_fingerprint_projector(input_model),
            authorizer=_Authorizer(dependencies, scope),
            decision=_Decision(input_model, dependencies, scope),
            emitted_message_names=(emitted,),
        )
        for name, input_model, emitted in specifications
    )


__all__ = [
    "ResourceCommandDependencies",
    "ResourceIntegrityValidator",
    "ResourceMessageReducer",
    "ResourceStateSelector",
    "resource_command_definitions",
    "resource_message_definitions",
]
