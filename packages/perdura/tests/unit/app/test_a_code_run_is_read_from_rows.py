"""A CodeRun is read by key, with its end, its calls and the answer that wrote it."""

from pathlib import Path

import pytest
from helpers.context_store import open_context_store
from helpers.conversation_rows import code_call, running_code
from helpers.work_rows import queued_inference
from perdura.app.code_run_facts import (
    code_run_operations,
    find_code_run,
    require_code_run,
    require_inference,
)
from perdura.contracts.dashboard.code_runs import DashboardCodeRunStatus
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    CodeRunRecord,
    CodeRunSettlement,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
)


async def test_running_and_ended_code_is_read_with_its_calls(tmp_path: Path) -> None:
    submission, claim, record = running_code("one")
    first = record.model_copy(
        update={"seq": 1, "inference_id": OperationId("inference")}
    )
    _, second_claim, other = running_code("two")
    second = CodeRunRecord.model_validate(
        {
            **other.model_dump(),
            "seq": 0,
            "inference_id": "inference",
            "settled_at": 9.0,
            "settled_message_id": "two-settled",
        }
    )
    settlement = CodeRunSettlement(
        claim=second_claim, outcome=CodeRunOutcome.FAILED, detail="It broke."
    )
    call = code_call("one", "shell.execute", {})
    store = await open_context_store(
        tmp_path / "context.db",
        queued_inference("inference"),
        submission,
        claim,
        first,
        second,
        settlement,
        call,
    )
    try:
        ended = await store.read(
            lambda rows: require_code_run(rows, str(second.code_run_id))
        )
        running = await store.read(
            lambda rows: require_code_run(rows, str(first.code_run_id))
        )
        assert (ended.number, running.number) == (0, 1)
        assert (ended.status, ended.error) == (
            DashboardCodeRunStatus.FAILED,
            "It broke.",
        )
        assert ended.settled_at == OccurredAt(9.0)
        assert (running.status, running.error) == (DashboardCodeRunStatus.RUNNING, None)
        assert await store.read(lambda rows: code_run_operations(rows, running)) == (
            call,
        )
        assert await store.read(lambda rows: code_run_operations(rows, ended)) == ()

        assert await store.read(lambda rows: find_code_run(rows, "none")) is None
        with pytest.raises(LookupError, match="none is absent"):
            await store.read(lambda rows: require_code_run(rows, "none"))
        with pytest.raises(ValueError, match="none"):
            await store.read(lambda rows: require_inference(rows, MessageId("none")))
    finally:
        await store.log.close()
