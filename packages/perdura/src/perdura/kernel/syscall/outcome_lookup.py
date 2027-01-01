"""Pure lookup for one already-recorded operation outcome."""

from __future__ import annotations

from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationRecord,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    recorded_failure_outcome,
)


def recorded_outcome(operation: OperationRecord) -> RecordedSyscallOutcome:
    """How an ended call ended, as its row states it."""

    operation_id, outcome = operation.operation_id, operation.outcome
    if outcome is None:
        raise LookupError(
            "syscall.outcome_lookup.recorded_outcome: unsettled operation "
            "has no recorded outcome; "
            f"operation_id={operation_id!r} phase={operation.phase.value!r}"
        )
    if outcome is OperationOutcome.SUCCEEDED:
        result = operation.result
        if result is None:
            raise ValueError(
                "syscall.outcome_lookup.recorded_outcome: succeeded "
                "operation has no result; "
                f"operation_id={operation_id!r}"
            )
        return RecordedSyscallSuccess(result=result)
    error = operation.error
    if error is None:
        raise ValueError(
            "syscall.outcome_lookup.recorded_outcome: failed operation "
            "has no error; "
            f"operation_id={operation_id!r}"
        )
    return recorded_failure_outcome(outcome, error)


__all__ = ["recorded_outcome"]
