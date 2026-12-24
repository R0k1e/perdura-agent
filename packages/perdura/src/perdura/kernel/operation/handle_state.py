"""The current Operation facts a result Handle exposes to its owner."""

import math

from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.notice.agent_context import AgentDataPlaneHandleOperation
from perdura.primitive.identities import OccurredAt


def operation_handle_state(
    record: OperationRecord, *, read: bool, observed_at: OccurredAt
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
        read=read,
    )
