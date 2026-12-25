"""Agent code that raises ``RunFailed`` fails its CodeRun with the Agent's reason.

The Agent's code runs in the real sandbox. A ``RunFailed`` that leaves the
code uncaught fails that CodeRun with the Agent's reason, with no WorkItem
behind it, wherever in the code it was raised. The model reads the failure
and its next reply, which calls no tool, ends the inference.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.http_app import open_test_http_client, read_test_context_state
from helpers.queued_inference import (
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.sdk import Client, ContextCreateRequest, ContextCreateSpec, IdempotencyKey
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

# The model waits for this code however long opening the WorkItem takes, so
# its failure is the code tool's result and not a later input.
_RAISE_OVER_OPEN_WORK = code_tool_turn(
    "Ending the Task as failed while the lookup is still open.",
    f"""lookup_work = await work.create(
    goal="Find the record.",
    refs=[],
    done_when=["the record is found"],
)
raise RunFailed("{_REASON}")""",
    wait=120.0,
)

# The model reads the failed CodeRun and ends its inference without a call.
_ACKNOWLEDGE = "The record could not be found."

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
            instructions=task,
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


def _failed_code_run(state: ContextState) -> CodeRunSettlement:
    (settled,) = state.code_runs.settled
    assert settled.outcome is CodeRunOutcome.FAILED, settled
    return settled


def _stated_reason(settled: CodeRunSettlement) -> str:
    return "\n".join((settled.detail, settled.traceback or ""))


@pytest.mark.anyio
async def test_a_last_statement_raise_fails_the_code_run_with_the_agents_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAIL-001: the raise ends the code, and no WorkItem is needed for it."""

    store_root = tmp_path / "instance"
    responses = (_LAST_STATEMENT_RAISE, _ACKNOWLEDGE)
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        async with open_test_http_client(store_root) as client:
            result = await _run(client, "find the record")

            assert result.after_failed_program().status is RunOutcomeStatus.RETURNED, (
                result
            )
            assert inference.request_count == 2
            assert _REASON in _stated_reason(_failed_code_run(result.state))


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The parameter selects one fixed raise-placement program; no generated command acquires dependencies.",
)
@pytest.mark.anyio
@pytest.mark.parametrize("placement", sorted(_RAISES_ELSEWHERE))
async def test_a_raise_anywhere_in_the_code_fails_its_code_run_with_its_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    placement: str,
) -> None:
    """An uncaught raise inside a branch, a handler or before other statements fails the CodeRun."""

    store_root = tmp_path / "instance"
    responses = (
        execute_python_turn(
            "Giving up where the problem showed.", _RAISES_ELSEWHERE[placement]
        ),
        _ACKNOWLEDGE,
    )
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        async with open_test_http_client(store_root) as client:
            result = await _run(client, f"find the record ({placement})")

            assert result.after_failed_program().status is RunOutcomeStatus.RETURNED, (
                result
            )
            assert inference.request_count == 2
            assert "gave up" in _stated_reason(_failed_code_run(result.state))


@pytest.mark.anyio
async def test_a_last_statement_raise_over_open_work_fails_the_code_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FAIL-003, FAIL-008: open work does not hold the failure, and stays open."""

    store_root = tmp_path / "instance"
    responses = (_RAISE_OVER_OPEN_WORK, _ACKNOWLEDGE)
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        async with open_test_http_client(store_root) as client:
            result = await _run(client, "find the record with open work")

            assert result.after_failed_program().status is RunOutcomeStatus.RETURNED, (
                result
            )
            assert inference.request_count == 2
            assert _REASON in _stated_reason(_failed_code_run(result.state))

            state = await read_test_context_state(store_root, result.context_id)
            (left_open,) = state.work.open_items(result.context_id)
            assert left_open.goal == "Find the record."
            assert left_open.phase is WorkPhase.ACTIVE


pytestmark = pytest.mark.contract_family("runtime.execution")
