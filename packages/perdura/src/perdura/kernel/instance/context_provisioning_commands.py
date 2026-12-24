"""Context provisioning declarations on the existing Instance command authority."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.tool.availability import AgentRole
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningPhase,
    ContextTombstone,
    deletion_subtree,
)

if TYPE_CHECKING:
    from perdura.kernel.instance.rows import InstanceTransaction

from perdura.abi.context import validate_context_instructions
from perdura.abi.notice.message_name import parse_message_name
from perdura.kernel.instance.context_provisioning import (
    ContextProvisioningIntent,
)
from perdura.kernel.messaging.message_tombstone import MessageTombstone
from perdura.primitive.identities import (
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
)
from pydantic import BaseModel, ConfigDict

PROVISION_CONTEXT = CommandName("instance.provision_context")
ACKNOWLEDGE_CONTEXT = CommandName("instance.acknowledge_context")
MARK_CONTEXTS_DELETING = CommandName("instance.mark_contexts_deleting")
MARK_CONTEXTS_DELETED = CommandName("instance.mark_contexts_deleted")
CONTEXT_PROVISIONING = parse_message_name("instance.context_provisioning")
CONTEXT_READY = parse_message_name("instance.context_ready")
CONTEXTS_DELETING = parse_message_name("instance.contexts_deleting")
CONTEXTS_DELETED = parse_message_name("instance.contexts_deleted")
CONTEXT_TOMBSTONE = parse_message_name("instance.context_tombstone")


class ProvisionContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    intent: ContextProvisioningIntent
    message_id: MessageId
    occurred_at: OccurredAt


class ContextReadyAcknowledged(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    provisioning_message_id: MessageId
    opened_message_id: MessageId


class AcknowledgeContext(ContextReadyAcknowledged):
    message_id: MessageId
    occurred_at: OccurredAt


class ContextsDeletionMarked(BaseModel):
    """One whole subtree, root first, is being deleted."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_ids: tuple[ContextId, ...]


class MarkContextsDeleting(ContextsDeletionMarked):
    message_id: MessageId
    occurred_at: OccurredAt


class ContextsDeleted(ContextsDeletionMarked):
    """The subtree's roots are removed; its entries are now tombstones."""

    deleted_at: OccurredAt


class MarkContextsDeleted(ContextsDeletionMarked):
    message_id: MessageId
    occurred_at: OccurredAt


class ContextTombstoned(BaseModel):
    """What a deleted Context's provisioning Message is replaced by."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    context_id: ContextId
    deleted_at: OccurredAt


_PROVISIONING = "instance:context-provisioning"
_DELETION = "instance:context-deletion"


def provision_context(tx: InstanceTransaction, data: ProvisionContext) -> None:
    intent = data.intent
    validate_context_instructions(intent.instructions)
    directory = tx.rows.contexts
    for tombstone in directory.deleted:
        if (
            tombstone.source_operation_identity == intent.source_operation_identity
            or tombstone.context_id == intent.context_id
            or tombstone.provisioning_message_id == data.message_id
        ):
            raise ValueError("A deleted Context is not provisioned again")
    for entry in directory.entries:
        if entry.intent.source_operation_identity == intent.source_operation_identity:
            if entry.intent != intent:
                raise ValueError(
                    "Provisioning operation reused with different creation inputs"
                )
            raise ValueError(
                "Provisioning operation already has a committed intent; use its receipt"
            )
        if entry.intent.context_id == intent.context_id:
            raise ValueError(
                "Context identity already belongs to another creation operation"
            )
        if entry.provisioning_message_id == data.message_id:
            raise ValueError(
                "Provisioning Message identity already belongs to another Context"
            )
    if intent.parent_context_id is None:
        if directory.personal_context_id is not None:
            raise ValueError("The Instance already has its ordinary personal Context")
    else:
        parent = directory.entry(intent.parent_context_id)
        if parent is None or parent.phase is not ContextProvisioningPhase.READY:
            raise ValueError(
                "Parent Context must acknowledge its provisioned store first"
            )
        if (intent.layer is AgentRole.WORKSPACE) != (
            parent.intent.layer is AgentRole.PERSONAL
        ):
            raise ValueError("A workspace, and only a workspace, belongs to Personal")
    tx.put(
        ContextDirectoryEntry(intent=intent, provisioning_message_id=data.message_id)
    )
    tx.fact(CONTEXT_PROVISIONING, intent, component=_PROVISIONING)


def acknowledge_context(tx: InstanceTransaction, data: AcknowledgeContext) -> None:
    entry = tx.rows.contexts.entry(data.context_id)
    if entry is None:
        raise LookupError(f"Context provisioning intent is absent: {data.context_id}")
    if entry.provisioning_message_id != data.provisioning_message_id:
        raise ValueError(
            "Context readiness acknowledgement names another provisioning intent"
        )
    if entry.phase is not ContextProvisioningPhase.INTENT:
        if entry.opened_message_id != data.opened_message_id:
            raise ValueError(
                "Context readiness was acknowledged by another opened Message"
            )
        raise ValueError(
            "Context readiness already has a committed acknowledgement; use its receipt"
        )
    tx.put(
        entry.model_copy(
            update={
                "phase": ContextProvisioningPhase.READY,
                "opened_message_id": data.opened_message_id,
            }
        )
    )
    tx.fact(
        CONTEXT_READY,
        ContextReadyAcknowledged(
            context_id=data.context_id,
            provisioning_message_id=data.provisioning_message_id,
            opened_message_id=data.opened_message_id,
        ),
        component=_PROVISIONING,
    )


def mark_contexts_deleting(tx: InstanceTransaction, data: MarkContextsDeleting) -> None:
    """Mark one whole READY subtree DELETING before any of its files go."""

    entries = _whole_subtree(tx.rows.contexts, data.context_ids)
    if any(entry.phase is ContextProvisioningPhase.INTENT for entry in entries):
        raise ValueError("A Context is deleted only after its store is ready")
    if all(entry.phase is ContextProvisioningPhase.DELETING for entry in entries):
        raise ValueError("The subtree is already marked deleting; use its receipt")
    tx.put(
        *(
            entry.model_copy(update={"phase": ContextProvisioningPhase.DELETING})
            for entry in entries
        )
    )
    tx.fact(
        CONTEXTS_DELETING,
        ContextsDeletionMarked(context_ids=data.context_ids),
        component=_DELETION,
    )


def mark_contexts_deleted(tx: InstanceTransaction, data: MarkContextsDeleted) -> None:
    """Leave each entry of a DELETING subtree, and its Message, as a tombstone."""

    entries = _whole_subtree(tx.rows.contexts, data.context_ids)
    if any(entry.phase is not ContextProvisioningPhase.DELETING for entry in entries):
        raise ValueError("Only a Context marked deleting becomes a tombstone")
    for entry in entries:
        intent = entry.intent
        tx.put(
            ContextTombstone(
                context_id=intent.context_id,
                provisioning_message_id=entry.provisioning_message_id,
                source_context_id=intent.source_context_id,
                source_run_id=intent.source_run_id,
                operation_id=intent.operation_id,
                deleted_at=data.occurred_at,
            )
        )
        tx.tombstones.append(
            MessageTombstone(
                message_id=entry.provisioning_message_id,
                replaced_name=CONTEXT_PROVISIONING,
                name=CONTEXT_TOMBSTONE,
                data=ContextTombstoned(
                    context_id=intent.context_id, deleted_at=data.occurred_at
                ),
            )
        )
    tx.fact(
        CONTEXTS_DELETED,
        ContextsDeleted(context_ids=data.context_ids, deleted_at=data.occurred_at),
        component=_DELETION,
    )


def _whole_subtree(
    directory: ContextDirectory, context_ids: tuple[ContextId, ...]
) -> tuple[ContextDirectoryEntry, ...]:
    if not context_ids:
        raise ValueError("A deletion names at least its root Context")
    root = context_ids[0]
    if directory.entry(root) is None:
        raise LookupError(f"Context is absent from the canonical directory: {root}")
    if root == directory.personal_context_id:
        raise ValueError("The personal Context cannot be deleted")
    if context_ids != deletion_subtree(directory, root):
        raise ValueError("A deletion names exactly one whole subtree, root first")
    return tuple(
        entry
        for context_id in context_ids
        if (entry := directory.entry(context_id)) is not None
    )
