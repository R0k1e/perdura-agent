"""Canonical Instance/Context Resource registration Messages and reducer."""

from __future__ import annotations

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
    ResourceStoreLocator,
)
from perdura.primitive.identities import ResourceId
from pydantic import BaseModel, ConfigDict

INSTANCE_RESOURCE_REGISTERED = parse_message_name("instance.resource_registered")
INSTANCE_RESOURCE_REMOVED = parse_message_name("instance.resource_removed")
CONTEXT_RESOURCE_REGISTERED = parse_message_name("context.resource_registered")
CONTEXT_RESOURCE_REMOVED = parse_message_name("context.resource_removed")


def resource_registered_name(scope: ResourceScope) -> MessageName:
    return parse_message_name(f"{scope.value}.resource_registered")


def resource_removed_name(scope: ResourceScope) -> MessageName:
    return parse_message_name(f"{scope.value}.resource_removed")


class ResourceRegistered(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    resource_id: ResourceId
    digest: ResourceDigest
    size: ByteCount
    media_type: MediaType
    locator: ResourceStoreLocator

    def record(self) -> ResourceRecord:
        return ResourceRecord.model_validate(self.model_dump(mode="python"))


class ResourceRemoved(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    resource_id: ResourceId


def reduce_resource_message(state: BaseModel, message: Message) -> ResourceState:
    current = require_closed_frozen_model_instance(
        state,
        model_type=ResourceState,
        location="resource.messages.reduce_resource_message.state",
    )
    registered_name = resource_registered_name(current.scope)
    removed_name = resource_removed_name(current.scope)
    if message.meta.name == removed_name:
        payload = require_closed_frozen_model_instance(
            message.data,
            model_type=ResourceRemoved,
            location=(
                "resource.messages.reduce_resource_message.removed_data "
                f"message_id={message.meta.id!r}"
            ),
        )
        if current.get(payload.resource_id) is None:
            raise ValueError(
                "Resource removal requires a registered same-scope reference; "
                f"resource_id={payload.resource_id!r} scope={current.scope.value!r}"
            )
        return ResourceState(
            scope=current.scope,
            export_heads=current.export_heads,
            records=tuple(
                record
                for record in current.records
                if record.resource_id != payload.resource_id
            ),
        )
    if message.meta.name != registered_name:
        raise ValueError(
            "Resource lifecycle Message scope mismatch; "
            f"state_scope={current.scope.value!r} "
            f"expected_names={(registered_name, removed_name)!r} "
            f"actual_name={message.meta.name!r}"
        )
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=ResourceRegistered,
        location=(
            "resource.messages.reduce_resource_message.data "
            f"message_id={message.meta.id!r}"
        ),
    )
    record = payload.record()
    if current.get(record.resource_id) is not None:
        raise ValueError(
            "ResourceId is already registered in the owning scope; "
            f"resource_id={record.resource_id!r} scope={current.scope.value!r}"
        )
    return ResourceState(
        scope=current.scope,
        records=(*current.records, record),
        export_heads=current.export_heads,
    )


__all__ = [
    "CONTEXT_RESOURCE_REGISTERED",
    "CONTEXT_RESOURCE_REMOVED",
    "INSTANCE_RESOURCE_REGISTERED",
    "INSTANCE_RESOURCE_REMOVED",
    "ResourceRegistered",
    "ResourceRemoved",
    "reduce_resource_message",
]
