"""Tell the execution that created an Agent about a result it delivered."""

from __future__ import annotations

from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.context.result_delivered import (
    CONTEXT_RESULT_DELIVERED,
    RECORD_CONTEXT_RESULT_DELIVERED,
    RecordContextResultDelivered,
)
from perdura.kernel.context.rows import INFERENCE, OPERATION, ContextTransaction
from perdura.kernel.inbox.claims import receive_own_fact
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.primitive.identities import CommandName, RuntimeComponentId


def record_result_delivered(
    tx: ContextTransaction, data: RecordContextResultDelivered
) -> None:
    """Make the delivered result an input of the Agent that asked for it."""

    if data.context_id != tx.context.context_id:
        raise ValueError("A delivered result is told in the creator's own Context")
    delivered = data.delivered
    operation = tx.get(OPERATION, str(delivered.operation_id))
    if operation is None:
        raise LookupError(f"Operation not found: {delivered.operation_id}")
    # The upgrade of a released store names no Run on the Operation a Step
    # made; the Run it was is the origin of its converted Inference.
    converted = operation.run_id is None and bool(
        tx.keys(INFERENCE, "legacy_run", str(delivered.owner_run_id))
    )
    if operation.run_id != delivered.owner_run_id and not converted:
        raise ValueError(
            "A delivered result is told to the execution that created its Agent"
        )
    tx.fact(
        data.message_id,
        CONTEXT_RESULT_DELIVERED,
        delivered,
        at=data.occurred_at,
        source=RuntimeMessageSource(
            kind=MessageSourceKind.RUNTIME,
            component_id=RuntimeComponentId("context-result-delivery"),
            content_authority=MessageAuthority.RUNTIME,
        ),
    )
    receive_own_fact(tx, delivered)


RESULT_DELIVERED_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    RECORD_CONTEXT_RESULT_DELIVERED: row_command(
        RecordContextResultDelivered, record_result_delivered
    ),
}


__all__ = ["RESULT_DELIVERED_COMMANDS"]
