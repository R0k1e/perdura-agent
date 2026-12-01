"""Startup retains the original ordered generic reconciliation contract."""

from dataclasses import dataclass

import pytest
from helpers.long_context_history import long_context
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import (
    OperationPhase,
    OperationRecord,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.app.recorded_operation import RecordedOperationRecovery
from perdura.app.syscall_reconciliation import (
    SyscallReconciliationEvidence,
    SyscallReconciliationUseCases,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, OperationId


@dataclass(frozen=True)
class _Runtime:
    state: ContextState

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert context_id == self.state.record.context_id
        return self.state

    def command_time(self) -> OccurredAt:
        raise AssertionError("reconciliation was replaced by the behavior probe")

    def new_deadline(self) -> LocalDeadline:
        raise AssertionError("reconciliation was replaced by the behavior probe")

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        raise AssertionError(
            f"unexpected submit: context_id={context_id!r} command={command!r} "
            f"deadline={deadline!r}"
        )


def _operation(
    state: ContextState, operation_id: str, phase: OperationPhase
) -> NativeOperationRecord:
    step = state.steps[-1]
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(operation_id),
        context_id=state.record.context_id,
        run_id=step.run_id,
        origin=StepOperationOrigin(step_id=step.step_id),
        request=SyscallRequest(
            name=SyscallName("tool.effect"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId(f"{operation_id}:request"),
        deadline_at=OccurredAt(30),
        requested_at=OccurredAt(1),
        phase=phase,
    )


@pytest.mark.anyio
async def test_startup_recovery_reconciles_every_nonterminal_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reconciled: list[OperationId] = []
    state = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    existing_nonterminal = [
        op.operation_id
        for op in state.operations.operations
        if op.phase in {OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING}
    ]

    async def capture(
        _use_cases: SyscallReconciliationUseCases,
        _runtime: object,
        *,
        context_id: ContextId,
        operation_id: OperationId,
        evidence: SyscallReconciliationEvidence,
    ) -> None:
        assert context_id == state.record.context_id
        del evidence
        reconciled.append(operation_id)

    async def no_durable_pending_effect(
        source: ContextState, operation: OperationRecord
    ) -> bool:
        # The proof reads the Context's current state.
        assert source == state.current_view()
        assert isinstance(operation.origin, StepOperationOrigin)
        return False

    monkeypatch.setattr(SyscallReconciliationUseCases, "reconcile", capture)
    state = state.model_copy(
        update={
            "operations": NativeOperationState(
                operations=(
                    *state.operations.operations,
                    _operation(state, "requested", OperationPhase.REQUEST_COMMITTED),
                    _operation(state, "executing", OperationPhase.EXECUTING),
                )
            )
        }
    )
    state = ContextState.model_validate(state.model_dump())
    await RecordedOperationRecovery(
        _Runtime(state), no_durable_pending_effect
    ).catch_up(state.record.context_id)
    assert reconciled == [
        *existing_nonterminal,
        OperationId("requested"),
        OperationId("executing"),
    ]
