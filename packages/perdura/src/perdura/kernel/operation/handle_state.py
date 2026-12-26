"""The current Operation facts a result Handle exposes to its owner."""

import math

from perdura.abi.execution.syscall import (
    OperationAuthorizationState,
    OperationPhase,
)
from perdura.abi.notice.data_plane_observation import AgentDataPlaneHandleOperation
from perdura.primitive.identities import OccurredAt

from .records import NativeOperationRecord


def operation_handle_state(
    record: NativeOperationRecord, *, read: bool, observed_at: OccurredAt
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
            if record.limit_seconds is None
            else max(1, round(record.limit_seconds))
        ),
        read=read,
        waits_for_approval=(
            record.phase is OperationPhase.REQUEST_COMMITTED
            and record.authorization is not None
            and record.authorization.state is OperationAuthorizationState.AWAITING
        ),
    )
