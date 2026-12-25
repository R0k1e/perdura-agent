"""Cancelled code leaves no traceback, so its end says why a call was refused."""

from pathlib import Path

import pytest
from helpers.lived_context import open_lived_context
from perdura.abi.execution.expected_failure import build_syscall_error
from perdura.abi.execution.syscall import (
    OperationOutcome,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.context_tail import settlement_text
from perdura.kernel.context.rows import CODE_RUN_SETTLEMENT
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
)
from perdura.primitive.identities import MessageId, OccurredAt

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_REASON = "Reading bill.txt is not permitted now."


@pytest.mark.parametrize(
    ("category", "traceback", "detail"),
    [
        (SyscallErrorCategory.POLICY, None, f"Permissions changed. {_REASON}"),
        (SyscallErrorCategory.EXTERNAL, None, "Permissions changed"),
        (SyscallErrorCategory.POLICY, "It was refused.", "Permissions changed"),
    ],
    ids=["refused", "failed", "told-by-the-traceback"],
)
async def test_the_end_of_cancelled_code_says_why_its_call_was_refused(
    tmp_path: Path, category: SyscallErrorCategory, traceback: str | None, detail: str
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        claim = await context.runs("code")
        call = await context.calls(claim, "communication.channel.send", {})
        error = build_syscall_error(
            PermissionError(_REASON),
            category=category,
            code=SyscallErrorCode("refused"),
            summary=_REASON,
            agent_sentence=_REASON,
            details={},
        )
        await context.happens(
            RECORD_OPERATION,
            RecordOperation(
                operation_id=call.operation_id,
                occurred_at=OccurredAt(context.time),
                end=OperationEnd(outcome=OperationOutcome.FAILED, error=error),
                end_message_id=MessageId("call-ended"),
            ),
        )

        await context.ends(
            claim,
            outcome=CodeRunOutcome.CANCELLED,
            detail="Permissions changed",
            traceback=traceback,
        )

        (settled,) = await context.store.read(
            lambda rows: rows.all(CODE_RUN_SETTLEMENT)
        )
        assert settled.detail == detail
        assert (_REASON in settlement_text(settled)) is (detail.endswith(_REASON))
    finally:
        await context.close()
