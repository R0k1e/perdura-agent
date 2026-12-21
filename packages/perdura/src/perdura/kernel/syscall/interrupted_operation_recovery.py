"""Shared recovery decisions for operations left unsettled by runtime loss."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from perdura.abi.execution.agent_failure import (
    CallOutcome,
    call_label,
    call_outcome_sentence,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationPhase,
    OperationRecord,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_CANCELLED,
    RECORD_SYSCALL_OUTCOME_UNKNOWN,
    RecordSyscallCancelled,
    RecordSyscallOutcomeUnknown,
)
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.primitive.identities import OccurredAt

RUNTIME_INTERRUPTED_BEFORE_EXECUTION = SyscallErrorCode(
    "runtime_interrupted_before_execution"
)
RUNTIME_INTERRUPTED_DURING_EXECUTION = SyscallErrorCode(
    "runtime_interrupted_during_execution"
)


@dataclass(frozen=True)
class InterruptedOperationDecision:
    """What one restart decides about an unsettled operation."""

    command: Command | None
    outcome_is_unknown: bool


_NOTHING_TO_SETTLE = InterruptedOperationDecision(
    command=None, outcome_is_unknown=False
)


@runtime_checkable
class InterruptedOperationRecovery(Protocol):
    """The rule a caller applies to an operation its runtime left unsettled."""

    def __call__(
        self,
        operation: OperationRecord,
        *,
        occurred_at: OccurredAt,
    ) -> InterruptedOperationDecision: ...


def _operation_call_label(operation: OperationRecord) -> str:
    """The call as the Agent reads it: tool and recorded, masked arguments."""

    request = operation.request
    tool = request.tool_name or str(request.name)
    return call_label(tool, request.arguments) or tool


def _not_started_command(
    operation: OperationRecord,
    *,
    occurred_at: OccurredAt,
    cause: str | None = None,
) -> Command:
    """Record one operation as never dispatched, with the cause if known."""

    command_id = derive_syscall_command_id(
        operation.operation_id,
        "runtime-interrupted-cancelled",
    )
    return Command(
        command_id=command_id,
        name=RECORD_SYSCALL_CANCELLED,
        data=RecordSyscallCancelled(
            operation_id=operation.operation_id,
            message_id=derive_message_id(command_id, 0),
            occurred_at=occurred_at,
            error=SyscallError(
                category=SyscallErrorCategory.INTERNAL,
                code=RUNTIME_INTERRUPTED_BEFORE_EXECUTION,
                developer=DeveloperDiagnostic(
                    summary="operation did not start, so it had no effect"
                    + ("" if cause is None else f": {cause}")
                ),
                agent_sentence=call_outcome_sentence(
                    _operation_call_label(operation), CallOutcome.NOT_STARTED, cause
                ),
                details={"operation_id": str(operation.operation_id)},
            ),
        ),
    )


def settle_interrupted_operation(
    operation: OperationRecord,
    *,
    occurred_at: OccurredAt,
) -> InterruptedOperationDecision:
    """Carry an interrupted operation's unknown status forward."""

    if operation.phase is OperationPhase.REQUEST_COMMITTED:
        if operation.authorization is not None:
            return _NOTHING_TO_SETTLE
        return InterruptedOperationDecision(
            command=_not_started_command(operation, occurred_at=occurred_at),
            outcome_is_unknown=False,
        )
    if operation.phase is not OperationPhase.EXECUTING:
        return _NOTHING_TO_SETTLE
    command_id = derive_syscall_command_id(
        operation.operation_id,
        "runtime-interrupted-outcome-unknown",
    )
    return InterruptedOperationDecision(
        command=Command(
            command_id=command_id,
            name=RECORD_SYSCALL_OUTCOME_UNKNOWN,
            data=RecordSyscallOutcomeUnknown(
                operation_id=operation.operation_id,
                message_id=derive_message_id(command_id, 0),
                occurred_at=occurred_at,
                error=SyscallError(
                    category=SyscallErrorCategory.INTERNAL,
                    code=RUNTIME_INTERRUPTED_DURING_EXECUTION,
                    developer=DeveloperDiagnostic(
                        summary=(
                            "operation started and its result was not recorded; "
                            "whether it took effect is unknown"
                        )
                    ),
                    agent_sentence=call_outcome_sentence(
                        _operation_call_label(operation), CallOutcome.OUTCOME_UNKNOWN
                    ),
                    details={"operation_id": str(operation.operation_id)},
                ),
            ),
        ),
        outcome_is_unknown=True,
    )


def cancel_unstarted_call(
    operation: OperationRecord, *, cause: str, occurred_at: OccurredAt
) -> Command:
    """End a call that was never dispatched and that nothing can dispatch now."""

    return _not_started_command(operation, occurred_at=occurred_at, cause=cause)


__all__ = [
    "RUNTIME_INTERRUPTED_BEFORE_EXECUTION",
    "RUNTIME_INTERRUPTED_DURING_EXECUTION",
    "InterruptedOperationDecision",
    "InterruptedOperationRecovery",
    "cancel_unstarted_call",
    "settle_interrupted_operation",
]
