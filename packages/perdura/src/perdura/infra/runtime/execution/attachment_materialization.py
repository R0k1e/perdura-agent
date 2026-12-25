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
    context_input_attachments,
)
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.plugin.artifact_materializer import materialize_confined_file
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.communication.queries import context_channels
from perdura.kernel.context.rows import (
    CHANNEL,
    MEMBERSHIP,
    MESSAGE,
    RESOURCE,
    context_of,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import ContextId

HeldAttachment = tuple[ResourceAttachment, ResourceRecord]


def context_attachments(rows: RowReader) -> tuple[HeldAttachment, ...]:
    """The stored attachments of every Channel this Context takes part in."""

    own = context_endpoint_id(context_of(rows).context_id)
    channels = {
        row.channel_id
        for row in rows.where(MEMBERSHIP, "endpoint", str(own))
        if (channel := rows.get(CHANNEL, str(row.channel_id))) is not None
        and channel.is_open
    }
    return tuple(
        (attachment, record)
        for message in rows.where(MESSAGE, "attached", "1")
        if message.channel_id in channels
        for attachment in message.attachments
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


def materialize_context_attachments(
    *,
    state: ContextState,
    instance_root: Path,
    context_id: ContextId,
    private_root: Path,
    only_missing: bool = False,
    selected_attachments: tuple[ResourceAttachment, ...] | None = None,
) -> None:
    """Ensure every committed attachment for one Context is present privately.

    Enumerates declared inputs and attachments on the Context's own channels,
    reads each backing blob
    from the Context content-addressed store, and writes it to
    ``<private_root>/attachments/<resource_id>/<name>``. Idempotent: an
    unchanged file is left untouched. Communication attachments without a
    registered resource are skipped while their state is incomplete. A declared
    input must already have its registered resource. ``only_missing`` writes
    the files that are not there and reads none that are. A Channel history
    read can supply the attachments of its authorized page to materialize only
    those files before returning their paths.
    """

    if state.record.context_id != context_id:
        raise ValueError("Attachment state belongs to another Context")
    declared = context_input_attachments(())
    if selected_attachments is None:
        context_channel_ids = frozenset(
            channel.definition.channel_id
            for channel in context_channels(state.communication, context_id)
        )
        attachments = (
            *declared,
            *(
                attachment
                for message in state.communication.all_messages()
                if message.channel_id in context_channel_ids
                for attachment in message.attachments
            ),
        )
    else:
        attachments = selected_attachments
    if not attachments:
        return
    resolved_private_root = private_root.resolve()
    store = ContentAddressedResourceStore(
        context_resources_root(instance_root, context_id).resolve()
    )
    materialized: set[Path] = set()
    for attachment in attachments:
        target = attachment_absolute_path(
            resolved_private_root, str(attachment.resource_id), attachment.name
        )
        if target in materialized or (only_missing and target.is_file()):
            continue
        record = state.resources.get(attachment.resource_id)
        if record is None:
            if attachment in declared:
                raise ValueError("A declared input has no registered resource")
            continue
        materialized.add(target)
        materialize_confined_file(
            root=resolved_private_root, target=target, content=store.read(record)
        )


__all__ = [
    "context_attachments",
    "materialize_attachments",
    "materialize_context_attachments",
]
