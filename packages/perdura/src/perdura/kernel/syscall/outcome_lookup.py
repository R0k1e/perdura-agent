"""Pure lookup for one already-recorded operation outcome."""

from __future__ import annotations

from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationState,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    recorded_failure_outcome,
)
from perdura.primitive.identities import OperationId


def lookup_recorded_outcome(
    state: OperationState,
    operation_id: OperationId,
) -> RecordedSyscallOutcome:
    operation = state.require(operation_id)
    outcome = operation.outcome
    if outcome is None:
        raise LookupError(
            "syscall.outcome_lookup.lookup_recorded_outcome: unsettled operation "
            "has no recorded outcome; "
            f"operation_id={operation_id!r} phase={operation.phase.value!r}"
        )
    if outcome is OperationOutcome.SUCCEEDED:
        result = operation.result
        if result is None:
            raise ValueError(
                "syscall.outcome_lookup.lookup_recorded_outcome: succeeded "
                "operation has no result; "
                f"operation_id={operation_id!r}"
            )
        return RecordedSyscallSuccess(result=result)
    error = operation.error
    if error is None:
        raise ValueError(
            "syscall.outcome_lookup.lookup_recorded_outcome: failed operation "
            "has no error; "
            f"operation_id={operation_id!r}"
        )
    return recorded_failure_outcome(outcome, error)


__all__ = ["lookup_recorded_outcome"]
