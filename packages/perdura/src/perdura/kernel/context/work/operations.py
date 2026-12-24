"""Which WorkItem one settled Work operation changed."""

from __future__ import annotations

from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.syscall import OperationOutcome, OperationRecord
from perdura.primitive.identities import WorkItemId

WORK_CHANGES = frozenset(
    {
        WorkOperation.CREATE,
        WorkOperation.START,
        WorkOperation.UPDATE,
        WorkOperation.COMPLETE,
        WorkOperation.CANCEL,
    }
)


def work_change(operation: OperationRecord) -> WorkOperation | None:
    """The change this Operation made, or None when it changed no WorkItem."""

    if operation.outcome is not OperationOutcome.SUCCEEDED:
        return None
    return next(
        (change for change in WORK_CHANGES if change.value == operation.request.name),
        None,
    )


def operation_work_item_id(operation: OperationRecord) -> WorkItemId | None:
    change = work_change(operation)
    if change is None:
        return None
    if change is WorkOperation.CREATE:
        owner = operation.succeeded_result.value
    else:
        owner = operation.request.arguments
    identity = owner.get("work_item_id") if isinstance(owner, dict) else None
    if not isinstance(identity, str) or not identity.strip():
        raise ValueError(
            f"A successful {change.value} requires its exact WorkItem identity; "
            f"operation_id={operation.operation_id!r}"
        )
    return WorkItemId(identity)


__all__ = ["WORK_CHANGES", "operation_work_item_id", "work_change"]
