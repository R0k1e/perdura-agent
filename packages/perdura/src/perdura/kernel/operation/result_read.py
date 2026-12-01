"""Whether a Task has read the result of an Operation."""

from __future__ import annotations

from perdura.abi.execution.run_owned_operations import OperationOperation
from perdura.abi.execution.syscall import OperationOutcome, OperationState


def operation_result_was_read(
    operations: OperationState,
    *,
    operation_id: str,
) -> bool:
    """Whether this Context already read the result of *operation_id*.

    The evidence is a recorded `operation.result.read` of that Operation which
    returned its terminal outcome -- a value, or the typed failure `get()`
    raises from it. A read that found nothing yet (`HandleNotReady`), one still
    in flight, or none at all is not a read of the result.
    """

    for record in operations.referring_to(operation_id):
        if str(record.request.name) != OperationOperation.RESULT_READ.value:
            continue
        if (
            record.outcome is OperationOutcome.SUCCEEDED
            and record.result is not None
            and record.result.value is not None
        ):
            return True
    return False


__all__ = ["operation_result_was_read"]
