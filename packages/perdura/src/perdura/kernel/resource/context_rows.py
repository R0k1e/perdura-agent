"""The Resources of a Context as rows: immutable bytes, named once."""

from __future__ import annotations

from collections.abc import Callable

from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.context.rows import RESOURCE, ContextTransaction
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.resource.commands import (
    RegisterResource,
    register_resource_command_name,
)
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.kernel.resource.messages import (
    ResourceRegistered,
    resource_registered_name,
)
from perdura.kernel.resource.models import ResourceRecord, ResourceScope
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    ResourceId,
    RuntimeComponentId,
)

_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("actor:resource-registration"),
)


def registered_resource(rows: RowReader, resource_id: ResourceId) -> ResourceRecord:
    """The Resource of this Context with that id."""

    record = rows.get(RESOURCE, str(resource_id))
    if record is None:
        raise ResourceNotRegistered(
            resource_id=resource_id, scope=ResourceScope.CONTEXT.value
        )
    return record


def context_resource_commands(
    bytes_match: Callable[[ContextId, ResourceRecord], bool],
) -> dict[CommandName, RowCommand[ContextTransaction]]:
    """The Resource Commands of one Context, whose store checks the bytes."""

    def register(tx: ContextTransaction, data: RegisterResource) -> None:
        record = data.record
        if not bytes_match(tx.context.context_id, record):
            raise ValueError(
                "Resource registration requires verified content integrity; "
                f"resource_id={record.resource_id!r}"
            )
        if tx.get(RESOURCE, str(record.resource_id)) is not None:
            raise ValueError(
                "ResourceId is already registered in the owning scope; "
                f"resource_id={record.resource_id!r} "
                f"scope={ResourceScope.CONTEXT.value!r}"
            )
        tx.put(record)
        tx.fact(
            data.message_id,
            resource_registered_name(ResourceScope.CONTEXT),
            ResourceRegistered.model_validate(record.model_dump(mode="python")),
            at=data.occurred_at,
            source=_SOURCE,
        )

    return {
        register_resource_command_name(ResourceScope.CONTEXT): row_command(
            RegisterResource, register
        )
    }


__all__ = ["context_resource_commands", "registered_resource"]
