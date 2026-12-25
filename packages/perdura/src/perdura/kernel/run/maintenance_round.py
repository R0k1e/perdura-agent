"""Durable Maintenance round and idle wake identity."""

from __future__ import annotations

from perdura.kernel.messaging.idempotency import derive_intent_digest
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
)


def idle_maintenance_inference_id(
    context_id: ContextId, settlement: MessageId
) -> OperationId:
    return OperationId(
        derive_intent_digest(
            "context.idle-maintenance", str(context_id), str(settlement)
        )
    )
