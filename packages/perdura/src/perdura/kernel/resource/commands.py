"""Pure owner-selected Resource registration Command decisions."""

from __future__ import annotations

from perdura.kernel.resource.models import ResourceRecord, ResourceScope
from perdura.primitive.identities import (
    CommandName,
    MessageId,
    OccurredAt,
    ResourceId,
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
