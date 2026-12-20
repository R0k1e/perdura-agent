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
from perdura.abi.resource_attachment import context_input_attachments
from perdura.infra.persistence.context.layout import context_resources_root
from perdura.infra.plugin.artifact_materializer import materialize_confined_file
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.kernel.communication.queries import context_channels
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId


def materialize_context_attachments(
    *,
    state: ContextState,
    instance_root: Path,
    context_id: ContextId,
    private_root: Path,
    only_missing: bool = False,
) -> None:
    """Ensure every committed attachment for one Context is present privately.

    Enumerates declared inputs and attachments on the Context's own channels,
    reads each backing blob
    from the Context content-addressed store, and writes it to
    ``<private_root>/attachments/<resource_id>/<name>``. Idempotent: an
    unchanged file is left untouched. Communication attachments without a
    registered resource are skipped while their state is incomplete. A declared
    input must already have its registered resource. ``only_missing`` writes
    the files that are not there and reads none that are.
    """

    if state.record.context_id != context_id:
        raise ValueError("Attachment state belongs to another Context")
    context_channel_ids = frozenset(
        channel.definition.channel_id
        for channel in context_channels(state.communication, context_id)
    )
    resolved_private_root = private_root.resolve()
    store = ContentAddressedResourceStore(
        context_resources_root(instance_root, context_id).resolve()
    )
    materialized: set[Path] = set()
    declared = context_input_attachments(())
    attachments = (
        *declared,
        *(
            attachment
            for message in state.communication.messages
            if message.channel_id in context_channel_ids
            for attachment in message.attachments
        ),
    )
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


__all__ = ["materialize_context_attachments"]
