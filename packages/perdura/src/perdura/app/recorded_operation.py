"""Startup convergence for durable operations abandoned by a prior owner."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

from perdura.abi.execution.syscall import OperationPhase, OperationRecord
from perdura.app.im_activation_completion import has_im_activation_delivery
from perdura.app.syscall_reconciliation import (
    LostOutcomeSettlement,
    SyscallReconciliationEvidence,
    SyscallReconciliationEvidenceKind,
    SyscallReconciliationRuntime,
    SyscallReconciliationUseCases,
    settle_lost_outcome_as_unknown,
)
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId, OperationId


class DurablePendingOperationProof(Protocol):
    async def __call__(
        self, state: ContextState, operation: OperationRecord
    ) -> bool: ...


@dataclass(frozen=True)
class RecordedOperationRecovery:
    runtime: SyscallReconciliationRuntime
    durable_pending: DurablePendingOperationProof
    lost_outcome: LostOutcomeSettlement = field(default=settle_lost_outcome_as_unknown)
    owns_live_operation: Callable[[OperationId], bool] = lambda _: False

    async def catch_up(self, context_id: ContextId) -> None:
        # Every unsettled Operation is current state, and so are the records
        # that prove one still owned, so catching up loads no history; only
        # settling a lost Operation does, through its Command.
        state = await self.runtime.current(context_id)
        operations = state.current_operations
        operation_ids = tuple(
            operation.operation_id
            for operation in operations.operations
            if operation.phase
            in {
                OperationPhase.REQUEST_COMMITTED,
                OperationPhase.EXECUTING,
            }
        )
        use_cases = SyscallReconciliationUseCases(lost_outcome=self.lost_outcome)
        for operation_id in operation_ids:
            # HTTP can admit an App command before this Context's observers
            # start. Its live owner holds the ID from admission to settlement.
            if self.owns_live_operation(operation_id):
                continue
            operation = operations.require(operation_id)
            if operation.phase is OperationPhase.EXECUTING and (
                has_im_activation_delivery(state, operation)
                or await self.durable_pending(state, operation)
            ):
                continue
            await use_cases.reconcile(
                self.runtime,
                context_id=context_id,
                operation_id=operation_id,
                evidence=SyscallReconciliationEvidence(
                    kind=SyscallReconciliationEvidenceKind.INSUFFICIENT,
                ),
            )


__all__ = ["RecordedOperationRecovery"]
