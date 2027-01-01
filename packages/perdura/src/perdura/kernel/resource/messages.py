"""Canonical Instance/Context Resource registration Messages and reducer."""

from __future__ import annotations

from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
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


__all__ = [
    "CONTEXT_RESOURCE_REGISTERED",
    "CONTEXT_RESOURCE_REMOVED",
    "INSTANCE_RESOURCE_REGISTERED",
    "INSTANCE_RESOURCE_REMOVED",
    "ResourceRegistered",
    "ResourceRemoved",
]
