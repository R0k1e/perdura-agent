"""The current Operation facts a result Handle exposes to its owner."""

import math

from perdura.abi.execution.syscall import OperationRecord, OperationState
from perdura.abi.notice.agent_context import AgentDataPlaneHandleOperation
from perdura.kernel.operation.result_read import operation_result_was_read
from perdura.primitive.identities import OccurredAt


def operation_handle_state(
    operations: OperationState, record: OperationRecord, *, observed_at: OccurredAt
) -> AgentDataPlaneHandleOperation:
    """Project the current record, using the terminal clock once it has ended."""
    measured_to = observed_at if record.outcome is None else record.terminal_clock
    return AgentDataPlaneHandleOperation(
        outcome=record.outcome,
        elapsed_seconds=max(
            0, math.floor(float(measured_to) - float(record.requested_at))
        ),
        deadline_seconds=(
            None
            if record.deadline_at is None
            else max(1, round(float(record.deadline_at) - float(record.requested_at)))
        ),
        read=operation_result_was_read(
            operations, operation_id=str(record.operation_id)
        ),
    )
