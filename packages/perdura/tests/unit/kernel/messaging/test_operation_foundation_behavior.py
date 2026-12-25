from __future__ import annotations

from pathlib import Path

from helpers.lived_context import open_lived_context
from perdura.abi.execution.syscall import (
    OperationOutcome,
    RecordedSyscallSuccess,
    SyscallResult,
)
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
)
from perdura.kernel.syscall.outcome_lookup import recorded_outcome
from perdura.primitive.identities import MessageId, OccurredAt
from perdura.primitive.operation_identity import derive_operation_id


def test_operation_identity_is_stable_for_step_and_ordinal() -> None:
    first = derive_operation_id(step_id="step-1", operation_ordinal=2)
    second = derive_operation_id(step_id="step-1", operation_ordinal=2)
    different_ordinal = derive_operation_id(step_id="step-1", operation_ordinal=3)

    assert first == second
    assert first != different_ordinal


async def test_recorded_terminal_outcome_is_read_without_external_execution(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        claim = await context.runs("code")
        call = await context.calls(claim, "clock.read", {})
        await context.happens(
            RECORD_OPERATION,
            RecordOperation(
                operation_id=call.operation_id,
                occurred_at=OccurredAt(context.time),
                end=OperationEnd(
                    outcome=OperationOutcome.SUCCEEDED,
                    result=SyscallResult(value={"epoch": 42}),
                ),
                end_message_id=MessageId("terminal"),
            ),
        )
        row = await context.store.read(
            lambda rows: rows.get(OPERATION, str(call.operation_id))
        )
        assert row is not None
        # The lookup returns only the committed value. No executor is supplied
        # or called, so a real effect cannot be fired.
        outcome = recorded_outcome(row.public_record())
    finally:
        await context.close()

    assert isinstance(outcome, RecordedSyscallSuccess)
    assert outcome.result == SyscallResult(value={"epoch": 42})
