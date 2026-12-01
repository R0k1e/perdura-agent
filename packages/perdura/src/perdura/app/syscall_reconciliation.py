"""Operator reconciliation for Syscalls with no recorded terminal outcome."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum, unique
from typing import Protocol, Self, runtime_checkable

from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    AppPortOperationOrigin,
    EventOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
)
from perdura.kernel.context.events.spawn import SHELL_INVOCATION
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import (
    derive_downstream_command_id,
    derive_message_id,
)
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.handle_terminal_command import (
    settled_handle_ready,
    terminal_syscall_command,
    terminal_syscall_command_name,
)
from perdura.kernel.run.authorization import authorization_wait_resumable
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RecordSyscallExecutionStarted,
)
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    OperationId,
)
from pydantic import BaseModel, ConfigDict, model_validator


@unique
class SyscallReconciliationEvidenceKind(StrEnum):
    PROVEN_SUCCESS = "proven_success"
    PROVEN_FAILURE = "proven_failure"
    INSUFFICIENT = "insufficient"


class SyscallReconciliationEvidence(BaseModel):
    """Closed authoritative evidence supplied by an operator."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: SyscallReconciliationEvidenceKind
    result: SyscallResult | None = None
    error: SyscallError | None = None

    @model_validator(mode="after")
    def _validate_terminal_payload(self) -> Self:
        if self.kind is SyscallReconciliationEvidenceKind.PROVEN_SUCCESS:
            if self.result is None or self.error is not None:
                raise ValueError(
                    "syscall reconciliation success evidence requires only a result"
                )
            return self
        if self.kind is SyscallReconciliationEvidenceKind.PROVEN_FAILURE:
            if self.error is None or self.result is not None:
                raise ValueError(
                    "syscall reconciliation failure evidence requires only an error"
                )
            return self
        if self.result is not None or self.error is not None:
            raise ValueError(
                "insufficient syscall reconciliation evidence cannot contain a "
                "terminal payload"
            )
        return self


@dataclass(frozen=True)
class LostOutcomeVerdict:
    """What one restart records for an operation whose result never became durable."""

    status: OperationOutcome
    error: SyscallError


@runtime_checkable
class LostOutcomeSettlement(Protocol):
    """The one rule a run applies to an operation dispatched but never settled.

    One implementation records the unresolved outcome. A withdrawn run does
    not commit a different fact. The projection that omits that uncertainty
    is chosen by the same ablation owner and is not a settlement.
    """

    def __call__(self, operation_id: OperationId) -> LostOutcomeVerdict: ...


def settle_lost_outcome_as_unknown(operation_id: OperationId) -> LostOutcomeVerdict:
    """Carry the effect's unresolved status forward, as the complete runtime does."""

    return LostOutcomeVerdict(
        status=OperationOutcome.OUTCOME_UNKNOWN,
        error=_recovery_error(
            category=SyscallErrorCategory.EXTERNAL,
            code="terminal_outcome_unavailable",
            summary="Effect may have run without a durable terminal result",
            operation_id=operation_id,
        ),
    )


class SyscallReconciliationRuntime(Protocol):
    def command_time(self) -> OccurredAt: ...

    async def snapshot(self, context_id: ContextId) -> ContextState: ...

    async def current(self, context_id: ContextId) -> ContextState: ...

    def new_deadline(self) -> LocalDeadline: ...

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt: ...


@dataclass(frozen=True)
class SyscallReconciliationUseCases:
    """Record only a terminal outcome established by authoritative evidence."""

    lost_outcome: LostOutcomeSettlement = field(default=settle_lost_outcome_as_unknown)

    async def reconcile(
        self,
        runtime: SyscallReconciliationRuntime,
        *,
        context_id: ContextId,
        operation_id: OperationId,
        evidence: SyscallReconciliationEvidence,
    ) -> AppendReceipt | None:
        state = await runtime.snapshot(context_id)
        operation = state.operations.require(operation_id)
        if operation.context_id != context_id:
            raise ValueError("Operation owner differs from its Context store")
        deadline = runtime.new_deadline()
        if operation.phase not in {
            OperationPhase.REQUEST_COMMITTED,
            OperationPhase.EXECUTING,
        }:
            return None
        occurred_at = runtime.command_time()
        context_shell = (
            isinstance(operation.origin, (EventOperationOrigin, AppPortOperationOrigin))
            and operation.request.name == SHELL_INVOCATION
        )
        if (
            context_shell
            and operation.phase is OperationPhase.REQUEST_COMMITTED
            and evidence.kind is SyscallReconciliationEvidenceKind.INSUFFICIENT
        ):
            return await self._record_settlement(
                runtime,
                context_id=context_id,
                operation=operation,
                status=OperationOutcome.CANCELLED,
                terminal_payload=_recovery_error(
                    category=SyscallErrorCategory.EXTERNAL,
                    code="shell_invocation_did_not_run",
                    summary="The shell invocation was interrupted before dispatch",
                    operation_id=operation_id,
                ),
                occurred_at=occurred_at,
                deadline=deadline,
            )
        if (
            operation.phase is OperationPhase.REQUEST_COMMITTED
            and operation.authorization is not None
            and evidence.kind is SyscallReconciliationEvidenceKind.INSUFFICIENT
        ):
            # A pre-effect wait is not an expired effect. A live goal resumes
            # it; a dead source is cancelled and is not retried as unknown.
            if authorization_wait_resumable(state, operation):
                return None
            return await self._record_settlement(
                runtime,
                context_id=context_id,
                operation=operation,
                status=OperationOutcome.CANCELLED,
                terminal_payload=_recovery_error(
                    category=SyscallErrorCategory.POLICY,
                    code="authorization_source_not_live",
                    summary=(
                        "Authorization wait cannot continue because its source "
                        "is no longer live"
                    ),
                    operation_id=operation_id,
                ),
                occurred_at=occurred_at,
                deadline=deadline,
            )
        if (
            operation.phase is OperationPhase.REQUEST_COMMITTED
            and evidence.kind is SyscallReconciliationEvidenceKind.INSUFFICIENT
            and (operation.deadline_at is None or occurred_at < operation.deadline_at)
        ):
            return None
        if (
            operation.phase is OperationPhase.REQUEST_COMMITTED
            and evidence.kind is SyscallReconciliationEvidenceKind.INSUFFICIENT
        ):
            return await self._record_settlement(
                runtime,
                context_id=context_id,
                operation=operation,
                status=OperationOutcome.TIMED_OUT,
                terminal_payload=_recovery_error(
                    category=SyscallErrorCategory.TIMEOUT,
                    code="deadline_expired_before_effect",
                    summary="Operation deadline expired before effect dispatch",
                    operation_id=operation_id,
                ),
                occurred_at=occurred_at,
                deadline=deadline,
            )
        if (
            operation.phase is OperationPhase.EXECUTING
            and evidence.kind is SyscallReconciliationEvidenceKind.INSUFFICIENT
        ):
            verdict = (
                settle_lost_outcome_as_unknown(operation_id)
                if context_shell
                else self.lost_outcome(operation_id)
            )
            return await self._record_settlement(
                runtime,
                context_id=context_id,
                operation=operation,
                status=verdict.status,
                terminal_payload=verdict.error,
                occurred_at=occurred_at,
                deadline=deadline,
            )
        if operation.phase is OperationPhase.EXECUTING and evidence.kind in {
            SyscallReconciliationEvidenceKind.PROVEN_SUCCESS,
            SyscallReconciliationEvidenceKind.PROVEN_FAILURE,
        }:
            return await self._record_proven_terminal(
                runtime,
                context_id=context_id,
                operation=operation,
                evidence=evidence,
                occurred_at=occurred_at,
                deadline=deadline,
            )
        if operation.phase is not OperationPhase.REQUEST_COMMITTED:
            raise ValueError(
                "SyscallReconciliationUseCases.reconcile requires an unmatched "
                "request; "
                f"context_id={context_id!r} operation_id={operation_id!r} "
                f"phase={operation.phase.value!r}"
            )
        execution_command_id = derive_downstream_command_id(
            operation.request_message_id,
            RECORD_SYSCALL_EXECUTION_STARTED,
        )
        await runtime.submit(
            context_id,
            Command(
                command_id=execution_command_id,
                name=RECORD_SYSCALL_EXECUTION_STARTED,
                data=RecordSyscallExecutionStarted(
                    operation_id=operation_id,
                    message_id=derive_message_id(execution_command_id, 0),
                    occurred_at=occurred_at,
                ),
            ),
            deadline=deadline,
        )
        return await self._record_proven_terminal(
            runtime,
            context_id=context_id,
            operation=operation,
            evidence=evidence,
            occurred_at=occurred_at,
            deadline=deadline,
        )

    async def _record_proven_terminal(
        self,
        runtime: SyscallReconciliationRuntime,
        *,
        context_id: ContextId,
        operation: OperationRecord,
        evidence: SyscallReconciliationEvidence,
        occurred_at: OccurredAt,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        if evidence.kind is SyscallReconciliationEvidenceKind.PROVEN_SUCCESS:
            result = evidence.result
            if result is None:
                raise ValueError(
                    "proven success reconciliation evidence is missing its result"
                )
            return await self._record_settlement(
                runtime,
                context_id=context_id,
                operation=operation,
                status=OperationOutcome.SUCCEEDED,
                terminal_payload=result,
                occurred_at=occurred_at,
                deadline=deadline,
            )

        error = evidence.error
        if error is None:
            raise ValueError(
                "proven failure reconciliation evidence is missing its error"
            )
        return await self._record_settlement(
            runtime,
            context_id=context_id,
            operation=operation,
            status=OperationOutcome.FAILED,
            terminal_payload=error,
            occurred_at=occurred_at,
            deadline=deadline,
        )

    async def _record_settlement(
        self,
        runtime: SyscallReconciliationRuntime,
        *,
        context_id: ContextId,
        operation: OperationRecord,
        status: OperationOutcome,
        terminal_payload: SyscallResult | SyscallError,
        occurred_at: OccurredAt,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        command_id = derive_downstream_command_id(
            operation.request_message_id,
            terminal_syscall_command_name(
                operation_id=operation.operation_id,
                status=status,
                terminal_payload=terminal_payload,
            ),
        )
        error_summary = (
            None
            if isinstance(terminal_payload, SyscallResult)
            else terminal_payload.developer.summary
        )
        command = terminal_syscall_command(
            operation_id=operation.operation_id,
            status=status,
            terminal_payload=terminal_payload,
            ready=settled_handle_ready(
                operation,
                status=status,
                error_summary=error_summary,
            ),
            command_id=command_id,
            occurred_at=occurred_at,
        )
        return await runtime.submit(context_id, command, deadline=deadline)


def _recovery_error(
    *,
    category: SyscallErrorCategory,
    code: str,
    summary: str,
    operation_id: OperationId,
) -> SyscallError:
    return SyscallError(
        category=category,
        code=SyscallErrorCode(code),
        developer=DeveloperDiagnostic(summary=summary),
        agent_sentence=stated_text_sentence(
            None, summary, FailureClause.DID_NOT_COMPLETE, subject="This call"
        ),
        details={"operation_id": str(operation_id)},
    )


__all__ = [
    "LostOutcomeSettlement",
    "LostOutcomeVerdict",
    "SyscallReconciliationEvidence",
    "SyscallReconciliationEvidenceKind",
    "SyscallReconciliationRuntime",
    "SyscallReconciliationUseCases",
    "settle_lost_outcome_as_unknown",
]
