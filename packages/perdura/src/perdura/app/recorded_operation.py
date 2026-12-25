"""Startup convergence for durable operations abandoned by a prior owner."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

from perdura.abi.execution.syscall import MessageOperationOrigin, OperationPhase
from perdura.app.im_activation_completion import has_im_activation_delivery
from perdura.app.im_setup_restart import SetupAccountExists, lost_setup_evidence
from perdura.app.syscall_reconciliation import (
    LostOutcomeSettlement,
    SyscallReconciliationEvidence,
    SyscallReconciliationEvidenceKind,
    SyscallReconciliationRuntime,
    SyscallReconciliationUseCases,
    settle_lost_outcome_as_unknown,
)
from perdura.primitive.identities import ContextId, OperationId


@dataclass(frozen=True)
class RecordedOperationRecovery:
    runtime: SyscallReconciliationRuntime
    lost_outcome: LostOutcomeSettlement = field(default=settle_lost_outcome_as_unknown)
    owns_live_operation: Callable[[OperationId], bool] = lambda _: False
    setup_account_exists: SetupAccountExists = lambda _context, _platform, _name: (
        False
    )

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
            if isinstance(operation.origin, MessageOperationOrigin):
                # The loop that sends it also ends an attempt that was cut off.
                continue
            if operation.phase is OperationPhase.EXECUTING and (
                has_im_activation_delivery(state, operation)
            ):
                continue
            evidence = (
                lost_setup_evidence(
                    context_id, operation, account_exists=self.setup_account_exists
                )
                if operation.phase is OperationPhase.EXECUTING
                else None
            )
            await use_cases.reconcile(
                self.runtime,
                context_id=context_id,
                operation_id=operation_id,
                evidence=evidence
                or SyscallReconciliationEvidence(
                    kind=SyscallReconciliationEvidenceKind.INSUFFICIENT,
                ),
            )


__all__ = ["RecordedOperationRecovery"]
