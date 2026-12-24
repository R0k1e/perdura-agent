"""Whether a Context has read the result of an Operation."""

from __future__ import annotations

from perdura.kernel.context.rows import OPERATION
from perdura.kernel.messaging.rows import RowReader


def operation_result_was_read(rows: RowReader, operation_id: str) -> bool:
    """Whether this Context already read the result of *operation_id*.

    The evidence is a recorded ``operation.result.read`` of that Operation which
    returned its terminal outcome: a value, or the typed failure awaiting the
    Handle raises from it. A read still in flight is not a read of the result.
    """

    return bool(rows.where(OPERATION, "read_result_of", operation_id))


__all__ = ["operation_result_was_read"]
