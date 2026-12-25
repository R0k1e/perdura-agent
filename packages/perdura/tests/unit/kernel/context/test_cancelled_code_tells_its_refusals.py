"""Cancelled code leaves no traceback, so its end says why a call was refused."""

from pathlib import Path

import anyio
import pytest
from helpers.aging_context import SOURCE
from helpers.live_code_run import code_call, with_operation
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.execution.expected_failure import build_syscall_error
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.kernel.context.code_run_definitions import SETTLE_CODE_RUN, SettleCodeRun
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.context_tail import settlement_text
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import CommandId, MessageId, OccurredAt, OperationId

pytestmark = pytest.mark.contract_family("permission.admission")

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
def test_the_end_of_cancelled_code_says_why_its_call_was_refused(
    tmp_path: Path, category: SyscallErrorCategory, traceback: str | None, detail: str
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    call = code_call(
        boundary, "communication.channel.send", operation_id=OperationId("call")
    )
    boundary.state = with_operation(
        boundary.state,
        call.model_copy(
            update={
                "phase": OperationPhase.SETTLED,
                "outcome": OperationOutcome.FAILED,
                "terminal_at": OccurredAt(11),
                "error": build_syscall_error(
                    PermissionError(_REASON),
                    category=category,
                    code=SyscallErrorCode("refused"),
                    summary=_REASON,
                    agent_sentence=_REASON,
                    details={},
                ),
            }
        ),
    )
    (claim,) = boundary.state.code_runs.running

    async def settle() -> None:
        await boundary.family.submit(
            Command(
                command_id=CommandId("settle"),
                name=SETTLE_CODE_RUN,
                data=SettleCodeRun(
                    message_id=MessageId("settled"),
                    occurred_at=OccurredAt(12),
                    source=SOURCE,
                    settlement=CodeRunSettlement(
                        claim=claim,
                        outcome=CodeRunOutcome.CANCELLED,
                        detail="Permissions changed",
                        traceback=traceback,
                    ),
                    progress_limit=1,
                ),
            ),
        )

    anyio.run(settle)
    (settled,) = boundary.state.code_runs.settled
    assert settled.detail == detail
    assert (_REASON in settlement_text(settled)) is (detail.endswith(_REASON))
