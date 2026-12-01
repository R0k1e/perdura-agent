"""Pure owner-selected Resource registration Command decisions."""

from __future__ import annotations

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.kernel.resource.messages import (
    ResourceRegistered,
    ResourceRemoved,
    reduce_resource_message,
    resource_registered_name,
    resource_removed_name,
)
from perdura.kernel.resource.models import ResourceRecord, ResourceScope, ResourceState
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    ResourceId,
    RuntimeComponentId,
)
from pydantic import BaseModel, ConfigDict

REGISTER_INSTANCE_RESOURCE = CommandName("instance.register_resource")
REMOVE_INSTANCE_RESOURCE = CommandName("instance.remove_resource")


class RegisterResource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    record: ResourceRecord
    message_id: MessageId
    occurred_at: OccurredAt


class RemoveResource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    resource_id: ResourceId
    message_id: MessageId
    occurred_at: OccurredAt


def register_resource_command_name(scope: ResourceScope) -> CommandName:
    return CommandName(f"{scope.value}.register_resource")


def remove_resource_command_name(scope: ResourceScope) -> CommandName:
    return CommandName(f"{scope.value}.remove_resource")


def decide_register_resource(
    command: RegisterResource, state: ResourceState, *, integrity_verified: bool
) -> tuple[Message, ...]:
    return _decide_registration(
        record=command.record,
        message_id=command.message_id,
        occurred_at=command.occurred_at,
        expected_scope=state.scope,
        name=resource_registered_name(state.scope),
        state=state,
        integrity_verified=integrity_verified,
    )


def decide_remove_resource(
    command: RemoveResource, state: ResourceState
) -> tuple[Message, ...]:
    return _decide_removal(
        resource_id=command.resource_id,
        message_id=command.message_id,
        occurred_at=command.occurred_at,
        expected_scope=state.scope,
        name=resource_removed_name(state.scope),
        state=state,
    )


def _decide_registration(
    *,
    record: ResourceRecord,
    message_id: MessageId,
    occurred_at: OccurredAt,
    expected_scope: ResourceScope,
    name: MessageName,
    state: ResourceState,
    integrity_verified: bool,
) -> tuple[Message, ...]:
    if state.scope is not expected_scope:
        raise ValueError(
            "Resource registration Command scope mismatch; "
            f"expected={expected_scope.value!r} actual={state.scope.value!r}"
        )
    if not integrity_verified:
        raise ValueError(
            "Resource registration requires verified content integrity; "
            f"resource_id={record.resource_id!r}"
        )
    message = Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:resource-registration"),
            ),
            at=occurred_at,
        ),
        data=ResourceRegistered.model_validate(record.model_dump(mode="python")),
    )
    reduce_resource_message(state, message)
    return (message,)


def _decide_removal(
    *,
    resource_id: ResourceId,
    message_id: MessageId,
    occurred_at: OccurredAt,
    expected_scope: ResourceScope,
    name: MessageName,
    state: ResourceState,
) -> tuple[Message, ...]:
    if state.scope is not expected_scope:
        raise ValueError(
            "Resource removal Command scope mismatch; "
            f"expected={expected_scope.value!r} actual={state.scope.value!r}"
        )
    if state.get(resource_id) is None:
        raise ValueError(
            "Resource removal target is not registered; "
            f"resource_id={resource_id!r} scope={state.scope.value!r}"
        )
    message = Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:resource-registration"),
            ),
            at=occurred_at,
        ),
        data=ResourceRemoved(resource_id=resource_id),
    )
    reduce_resource_message(state, message)
    return (message,)
