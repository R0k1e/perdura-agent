"""Canonical Job-owned Syscall aggregate."""

from perdura.abi.execution.syscall import (
    OperationPhase,
    OperationRecord,
    OperationState,
    RecordedSyscallCancelled,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    RecordedSyscallTimedOut,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.kernel.syscall.outcome_lookup import recorded_outcome
from perdura.primitive.identities import OperationId

__all__ = [
    "OperationId",
    "OperationPhase",
    "OperationRecord",
    "OperationState",
    "RecordedSyscallCancelled",
    "RecordedSyscallFailure",
    "RecordedSyscallOutcome",
    "RecordedSyscallSuccess",
    "RecordedSyscallTimedOut",
    "SyscallError",
    "SyscallErrorCategory",
    "SyscallErrorCode",
    "SyscallName",
    "SyscallRequest",
    "SyscallResult",
    "recorded_outcome",
]
