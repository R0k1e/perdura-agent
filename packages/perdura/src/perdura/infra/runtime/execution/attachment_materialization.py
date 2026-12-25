"""Materialize Context declared inputs and communication attachments below the Context private root.

Single runtime authority that makes uploaded or received attachment files
readable by the Agent under ``me.agentdir/attachments``.
Derived from the goal signature and communication state plus the content-addressed
resource store, so it is idempotent and restart-safe: re-running it after
recovery restores every committed attachment without any live upload action
having to re-run. Shares the atomic, confined, skip-if-equal write primitive
with pinned plugin artifact materialization.
"""

from __future__ import annotations

from pathlib import Path

from perdura.abi.execution.workdir import attachment_absolute_path
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.resource_attachment import (
    ResourceAttachment,
)
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.plugin.artifact_materializer import materialize_confined_file
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.context.rows import (
    CHANNEL,
    DELEGATION,
    MEMBERSHIP,
    MESSAGE,
    RESOURCE,
    context_of,
)
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import ContextId

HeldAttachment = tuple[ResourceAttachment, ResourceRecord]


def context_attachments(rows: RowReader) -> tuple[HeldAttachment, ...]:
    """The files of every Channel of this Context and of the tasks it delegated."""

    own = context_endpoint_id(context_of(rows).context_id)
    channels = {
        row.channel_id
        for row in rows.where(MEMBERSHIP, "endpoint", str(own))
        if (channel := rows.get(CHANNEL, str(row.channel_id))) is not None
        and channel.is_open
    }
    return held_attachments(
        rows,
        (
            *(
                attachment
                for message in rows.where(MESSAGE, "attached", "1")
                if message.channel_id in channels
                for attachment in message.attachments
            ),
            *(
                attachment
                for _number, delegation in rows.readable(
                    DELEGATION, RowPage(lookup=("attached", "1"))
                )
                if not isinstance(delegation, StoredRowInvalid)
                and delegation.outcome is not None
                for attachment in delegation.outcome.attachments
            ),
        ),
    )


def held_attachments(
    rows: RowReader, attachments: tuple[ResourceAttachment, ...]
) -> tuple[HeldAttachment, ...]:
    """These attachments with what the Context stores of each."""

    return tuple(
        (attachment, record)
        for attachment in attachments
        if (record := rows.get(RESOURCE, str(attachment.resource_id))) is not None
    )


def materialize_attachments(
    held: tuple[HeldAttachment, ...],
    *,
    instance_root: Path,
    context_id: ContextId,
    private_root: Path,
) -> None:
    """Write each attachment that is not yet in the Agent's own directory."""

    root = private_root.resolve()
    store = ContentAddressedResourceStore(
        context_resources_root(instance_root, context_id).resolve()
    )
    for attachment, record in held:
        target = attachment_absolute_path(
            root, str(attachment.resource_id), attachment.name
        )
        if not target.is_file():
            materialize_confined_file(
                root=root, target=target, content=store.read(record)
            )


__all__ = [
    "context_attachments",
    "held_attachments",
    "materialize_attachments",
]
