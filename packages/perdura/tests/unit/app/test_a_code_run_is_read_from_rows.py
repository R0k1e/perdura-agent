"""A CodeRun is read by key, with its end, its calls and the answer that wrote it."""

from pathlib import Path

import pytest
from helpers.context_store import open_context_store
from helpers.conversation_rows import code_call, running_code
from helpers.work_rows import queued_inference
from perdura.abi.tool.effect import ToolEffect
from perdura.app.code_run_facts import (
    code_run_operations,
    find_code_run,
    require_code_run,
    require_inference,
)
from perdura.app.operation_views import operation_view
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunOrigin,
    DashboardCodeRunStatus,
    DashboardCodeRunView,
    DashboardOperationView,
)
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
from pydantic import ValidationError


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


def test_operation_view_marks_only_external_mutating_effects() -> None:
    def make_op(name: str, effect: ToolEffect | None):
        base = code_call("one", name, {})
        return base.model_copy(
            update={"request": base.request.model_copy(update={"tool_effect": effect})}
        )

    assert (
        operation_view(make_op("work.create", ToolEffect.MUTATE)).external_effect
        is False
    )
    assert (
        operation_view(
            make_op("event.register_subscription", ToolEffect.MUTATE)
        ).external_effect
        is False
    )
    assert (
        operation_view(make_op("web.request", ToolEffect.OBSERVE)).external_effect
        is False
    )
    assert (
        operation_view(make_op("shell.execute", ToolEffect.MUTATE)).external_effect
        is True
    )
    assert (
        operation_view(
            make_op("communication.post_message", ToolEffect.MUTATE)
        ).external_effect
        is True
    )
    assert operation_view(make_op("shell.execute", None)).external_effect is True


def test_code_run_view_requires_non_null_wake_kind() -> None:
    payload = {
        "context_id": "ctx-1",
        "code_run_id": "r_1",
        "number": 0,
        "inference_id": None,
        "origin": DashboardCodeRunOrigin.INFERENCE,
        "title": "Check",
        "status": DashboardCodeRunStatus.SUCCEEDED,
        "submitted_at": 1.0,
        "started_at": 1.0,
        "settled_at": 2.0,
    }
    with pytest.raises(ValidationError):
        DashboardCodeRunView.model_validate(payload)
    with pytest.raises(ValidationError):
        DashboardCodeRunView.model_validate({**payload, "wake_kind": None})


def test_operation_view_requires_explicit_external_effect() -> None:
    with pytest.raises(ValidationError):
        DashboardOperationView.model_validate(
            {
                "operation_id": "op-1",
                "name": "work.create",
                "outcome": "succeeded",
                "certainty": "terminal_result",
                "args_excerpt": "{}",
            }
        )
