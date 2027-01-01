"""A Context directory changed by the Commands that own it."""

from __future__ import annotations

from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
)
from perdura.kernel.instance.context_provisioning_commands import (
    AcknowledgeContext,
    MarkContextsDeleted,
    MarkContextsDeleting,
    ProvisionContext,
)
from perdura.primitive.identities import ContextId, MessageId, OccurredAt
from pydantic import BaseModel

from helpers.instance_rows import after_commands, instance_rows


def _after(directory: ContextDirectory, data: BaseModel) -> ContextDirectory:
    return after_commands(instance_rows(contexts=directory), data).contexts


def admit_context_intent(
    directory: ContextDirectory,
    intent: ContextProvisioningIntent,
    message_id: MessageId,
) -> ContextDirectory:
    return _after(
        directory,
        ProvisionContext(
            intent=intent, message_id=message_id, occurred_at=OccurredAt(1)
        ),
    )


def acknowledge_context_ready(
    directory: ContextDirectory,
    context_id: ContextId,
    provisioning_message_id: MessageId,
    opened_message_id: MessageId,
) -> ContextDirectory:
    return _after(
        directory,
        AcknowledgeContext(
            context_id=context_id,
            provisioning_message_id=provisioning_message_id,
            opened_message_id=opened_message_id,
            message_id=MessageId(f"{opened_message_id}:ready"),
            occurred_at=OccurredAt(1),
        ),
    )


def mark_contexts_deleting(
    directory: ContextDirectory, context_ids: tuple[ContextId, ...]
) -> ContextDirectory:
    return _after(
        directory,
        MarkContextsDeleting(
            context_ids=context_ids,
            message_id=MessageId("contexts-deleting"),
            occurred_at=OccurredAt(1),
        ),
    )


def mark_contexts_deleted(
    directory: ContextDirectory,
    context_ids: tuple[ContextId, ...],
    deleted_at: OccurredAt,
) -> ContextDirectory:
    return _after(
        directory,
        MarkContextsDeleted(
            context_ids=context_ids,
            message_id=MessageId("contexts-deleted"),
            occurred_at=deleted_at,
        ),
    )


__all__ = [
    "acknowledge_context_ready",
    "admit_context_intent",
    "mark_contexts_deleted",
    "mark_contexts_deleting",
]
