"""A public Run whose Agent ends its Task as failed by raising ``RunFailed``.

The Agent's code runs in the real sandbox and the Run is settled by the real
Job. A ``RunFailed`` that leaves a Step uncaught ends the Run as a goal
failure whose error is the Agent's reason, with no WorkItem behind it,
wherever in the Step it was raised.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import (
    open_test_http_client,
    read_test_context_state,
    read_test_context_steps,
)
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.context.work.records import WorkPhase
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextGoalErrorCode,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_OWNED_CONTEXT_PERMISSIONS = PermissionRulesDraft()

_REASON = "the record the caller asked for does not exist"

_LAST_STATEMENT_RAISE = execute_python_turn(
    "Ending the Task as failed.",
    f"""looked = ["the index", "the archive"]
raise RunFailed("{_REASON}")""",
)

_RAISE_OVER_OPEN_WORK = execute_python_turn(
    "Ending the Task as failed while the lookup is still open.",
    f"""lookup_work = await work.create(
    goal="Find the record.",
    refs=[],
    done_when=["the record is found"],
)
await lookup_work.start()
raise RunFailed("{_REASON}")""",
)

_RETURN_A_FINDING = execute_python_turn(
    "Returning the finding instead.",
    """return {"found": False}""",
)

_RAISES_ELSEWHERE = {
    "except": """try:
    raise LookupError("no such record")
except LookupError:
    raise RunFailed("gave up in the handler")""",
    "if": """missing = True
if missing:
    raise RunFailed("gave up in the branch")""",
    "followed-by-a-statement": """raise RunFailed("gave up before the end")
looked = True""",
}


async def _run(client: Client, task: str):
    result = await client.contexts.create(
        ContextCreateRequest(
            goal=task,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result, Success), result
    result = await wait_for_context_completion(
        client, SdkContextId(result.unwrap().context_id)
    )
    assert isinstance(result, Success)
    return result.unwrap()


@pytest.mark.anyio
async def test_a_last_statement_raise_fails_the_run_with_the_agents_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAIL-001: the raise ends the Task, and no WorkItem is needed for it."""

    store_root = tmp_path / "instance"
    responses = (_LAST_STATEMENT_RAISE,)
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        async with open_test_http_client(store_root) as client:
            result = await _run(client, "find the record")

            assert result.execution_error is not None
            assert result.execution_error.code is ContextGoalErrorCode.RUN_FAILURE, (
                result
            )
            assert result.execution_error is not None
            assert result.execution_error.message == _REASON
            assert inference.request_count == 1

            steps = await read_test_context_steps(store_root, result.context_id)
            assert tuple(step.status for step in steps) == ("error",)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The parameter selects one fixed raise-placement program; no generated command acquires dependencies.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("placement", sorted(_RAISES_ELSEWHERE))
async def test_a_raise_anywhere_in_the_step_fails_the_run_with_its_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    placement: str,
) -> None:
    """An uncaught raise inside a branch, a handler or before other statements ends the goal."""

    store_root = tmp_path / "instance"
    responses = (
        execute_python_turn(
            "Giving up where the problem showed.", _RAISES_ELSEWHERE[placement]
        ),
    )
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        async with open_test_http_client(store_root) as client:
            result = await _run(client, f"find the record ({placement})")

            assert result.execution_error is not None
            assert result.execution_error.code is ContextGoalErrorCode.RUN_FAILURE, (
                result
            )
            assert result.execution_error.message.startswith("gave up")
            assert inference.request_count == 1


@pytest.mark.anyio
async def test_a_last_statement_raise_over_open_work_fails_the_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAIL-003, FAIL-008: open work does not hold the failure, and stays open."""

    store_root = tmp_path / "instance"
    responses = (_RAISE_OVER_OPEN_WORK,)
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        async with open_test_http_client(store_root) as client:
            result = await _run(client, "find the record with open work")

            assert result.execution_error is not None
            assert result.execution_error.code is ContextGoalErrorCode.RUN_FAILURE, (
                result
            )

            assert result.execution_error is not None

            assert result.execution_error.message == _REASON

            assert inference.request_count == 1

            state = await read_test_context_state(store_root, result.context_id)

            (left_open,) = state.work.open_items(result.context_id)

            assert left_open.goal == "Find the record."

            assert left_open.phase is WorkPhase.ACTIVE


pytestmark = pytest.mark.contract_family("runtime.execution")
