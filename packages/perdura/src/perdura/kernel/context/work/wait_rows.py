"""What a WorkItem waits for, on rows.

An owner declares one wait on an item. It ends when a reply by someone else
answers the named message, when the named call has an outcome, or when the
named WorkItem has ended. Whoever writes that end clears the wait beside it.
"""

from __future__ import annotations

from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.kernel.context.rows import (
    DELEGATION,
    MESSAGE,
    OPERATION,
    WORK_ITEM,
    ContextTransaction,
    context_of,
)
from perdura.kernel.context.work.records import WorkWait, WorkWaitKind
from perdura.kernel.messaging.rows import RowReader


def wait_for(rows: RowReader, target_id: str) -> WorkWait | None:
    """The wait one id of this Context names, or None when it names nothing here."""

    if rows.get(MESSAGE, target_id) is not None:
        kind = WorkWaitKind.MESSAGE
    elif rows.get(OPERATION, target_id) is not None:
        kind = WorkWaitKind.OPERATION
    elif rows.get(WORK_ITEM, target_id) is not None or rows.where(
        DELEGATION, "work_item", target_id
    ):
        kind = WorkWaitKind.WORK_ITEM
    else:
        return None
    return WorkWait(kind=kind, target_id=target_id)


def wait_ended(rows: RowReader, wait: WorkWait) -> bool:
    """Whether what the wait names has already ended."""

    if wait.kind is WorkWaitKind.MESSAGE:
        own = context_endpoint_id(context_of(rows).context_id)
        return any(
            reply.sender_endpoint_id != own
            for reply in rows.where(MESSAGE, "reply_to", wait.target_id)
        )
    if wait.kind is WorkWaitKind.OPERATION:
        operation = rows.get(OPERATION, wait.target_id)
        return operation is None or operation.outcome is not None
    item = rows.get(WORK_ITEM, wait.target_id)
    if item is not None:
        return item.phase.is_terminal
    # A delegated WorkItem lives in its owner's store; the delegation records
    # its end.
    return all(
        delegation.outcome is not None
        for delegation in rows.where(DELEGATION, "work_item", wait.target_id)
    )


def end_waits(tx: ContextTransaction, kind: WorkWaitKind, target_id: str) -> None:
    """Clear the wait of every open WorkItem that waited for this end."""

    ended = WorkWait(kind=kind, target_id=target_id)
    for item in tx.where(WORK_ITEM, *WORK_ITEM.unfinished):
        if item.waiting_for == ended:
            tx.put(item.model_copy(update={"waiting_for": None}))


__all__ = ["end_waits", "wait_ended", "wait_for"]
