"""Instance Resource registration: one row per registered Resource."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.kernel.resource.commands import RegisterResource, RemoveResource
from perdura.kernel.resource.messages import (
    INSTANCE_RESOURCE_REGISTERED,
    INSTANCE_RESOURCE_REMOVED,
    ResourceRegistered,
    ResourceRemoved,
)
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import MessageId, ResourceId

if TYPE_CHECKING:
    from perdura.kernel.instance.rows import InstanceTransaction


def register_resource(tx: InstanceTransaction, data: RegisterResource) -> None:
    if not tx.verify_resource(data.record):
        raise ValueError(
            "Resource registration requires verified content integrity; "
            f"resource_id={data.record.resource_id!r}"
        )
    register_instance_resource(tx, data.record, component="actor:resource-registration")


def remove_resource(tx: InstanceTransaction, data: RemoveResource) -> None:
    remove_instance_resource(
        tx, data.resource_id, component="actor:resource-registration"
    )


def register_instance_resource(
    tx: InstanceTransaction,
    record: ResourceRecord,
    *,
    message_id: MessageId | None = None,
    component: str = "actor:backend:plugins",
) -> None:
    if tx.rows.resources.get(record.resource_id) is not None:
        raise ValueError(
            "ResourceId is already registered in the owning scope; "
            f"resource_id={record.resource_id!r} scope='instance'"
        )
    tx.put(record)
    tx.fact(
        INSTANCE_RESOURCE_REGISTERED,
        ResourceRegistered.model_validate(record.model_dump(mode="python")),
        message_id=message_id,
        component=component,
    )


def remove_instance_resource(
    tx: InstanceTransaction,
    resource_id: ResourceId,
    *,
    message_id: MessageId | None = None,
    component: str = "actor:backend:plugins",
) -> None:
    record = tx.rows.resources.get(resource_id)
    if record is None:
        raise ValueError(
            "Resource removal target is not registered; "
            f"resource_id={resource_id!r} scope='instance'"
        )
    tx.delete(record)
    tx.fact(
        INSTANCE_RESOURCE_REMOVED,
        ResourceRemoved(resource_id=resource_id),
        message_id=message_id,
        component=component,
    )


__all__ = [
    "register_instance_resource",
    "register_resource",
    "remove_instance_resource",
    "remove_resource",
]
