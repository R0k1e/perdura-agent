"""An input that says a call ended holds only which one; its row says how."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
from helpers.lived_context import LivedContext, open_lived_context
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.abi.json import JsonObject
from perdura.kernel.context.rows import INPUT
from perdura.kernel.inbox.said_rows import what_input_says
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallExecutionStarted,
)
from perdura.primitive.identities import MessageId, OccurredAt

pytestmark = pytest.mark.anyio

_End = Callable[[LivedContext, NativeOperationRecord], Awaitable[object]]


@pytest.mark.parametrize(
    ("ends", "said"),
    [
        (lambda context, call: context.returns(call, {"exit": 0}), "result"),
        (lambda context, call: context.breaks(call), "error"),
        (
            lambda context, call: context.breaks(call, OperationOutcome.CANCELLED),
            "error",
        ),
    ],
)
async def test_the_model_reads_how_a_call_ended_after_its_code(
    tmp_path: Path, ends: _End, said: str
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        inference = await context.answers(await context.hears("Run make."))
        claim = await context.runs("code", inference)
        call = await context.calls(
            claim,
            "shell.external",
            {"command": "make"},
            phase=OperationPhase.REQUEST_COMMITTED,
        )
        await context.asks(call, MessageId("card"))
        await context.ends(claim)
        at = OccurredAt(context.time + 1)
        await context.happens(
            RECORD_OPERATION,
            RecordOperation(
                operation_id=call.operation_id,
                occurred_at=at,
                started=RecordSyscallExecutionStarted(
                    operation_id=call.operation_id,
                    message_id=MessageId("started"),
                    occurred_at=at,
                ),
            ),
        )
        await ends(context, await context.call(call.operation_id))
        row = await context.call(call.operation_id)

        def read(rows: RowReader) -> list[tuple[object, object]]:
            return [
                (entry.body, what_input_says(rows, entry).body)
                for entry in rows.where(INPUT, "unclaimed", "1")
                if entry.message_id == row.terminal_message_id
            ]

        ((stored, read_by_model),) = await context.store.read(read)
    finally:
        await context.close()

    ending: JsonObject = row.model_dump(mode="json")
    assert stored == {"operation_id": call.operation_id}
    assert read_by_model == {
        "operation_id": call.operation_id,
        said: ending[said],
    }
