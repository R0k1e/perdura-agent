"""Agent code that raises ``RunFailed`` fails its CodeRun with the Agent's reason.

The Agent's code runs in the real sandbox. A ``RunFailed`` that leaves the
code uncaught fails that CodeRun with the Agent's reason, with no WorkItem
behind it, wherever in the code it was raised. The model reads the failure
and its next reply, which calls no tool, ends the inference. A WorkItem the
code left open then brings the one idle reminder.
"""

from __future__ import annotations

import json
from pathlib import Path

import anyio
import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.context_view import ContextView
from helpers.http_app import open_test_http_client, read_test_context_state
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.permission import (
    PermissionRulesDraft,
)
from perdura.kernel.context.code_run_state import CodeRunOutcome, CodeRunSettlement
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.run.models import RunPhase
from perdura.primitive.identities import ContextId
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

# The reply to the reminder of a WorkItem the code left open.
_LEAVE_OPEN = "The lookup stays open."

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


def _failed_code_run(state: ContextView) -> CodeRunSettlement:
    (settled,) = state.code_run_ends
    assert settled.outcome is CodeRunOutcome.FAILED, settled
    return settled


async def _after_the_idle_reminder(
    store_root: Path, context_id: ContextId
) -> ContextView:
    """The state once the reminder's inference ended too.

    The reminder is committed after the first inference ended, so work can look
    stopped on either side of it.
    """

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while True:
            state = await read_test_context_state(store_root, context_id)
            if len(state.inference_facts) == 2 and state.active_inference is None:
                return state
            await anyio.sleep(0.02)


def _tool_results(inference: QueuedInferenceServer, request: int) -> str:
    payload = inference.received_payloads[request]
    assert isinstance(payload, dict)
    return json.dumps(
        [
            item
            for item in payload.get("messages") or payload["input"]
            if item.get("role") == "tool" or item.get("type") == "function_call_output"
        ]
    )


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
    responses = (_RAISE_OVER_OPEN_WORK, _ACKNOWLEDGE, _LEAVE_OPEN)
    async with scripted_inference(store_root, monkeypatch, responses) as inference:
        async with open_test_http_client(store_root) as client:
            result = await _run(client, "find the record with open work")
            state = await _after_the_idle_reminder(store_root, result.context_id)

            assert inference.request_count == 3
            answered, reminded = state.inference_facts
            assert answered.phase is RunPhase.SUCCEEDED, answered
            assert reminded.phase is RunPhase.SUCCEEDED, reminded
            # The model reads the failure in the inference that ran the code,
            # and only the next one is the reminder of the open WorkItem.
            assert _REASON in _tool_results(inference, 1)
            assert "work.idle_reminded" not in json.dumps(
                inference.received_payloads[1]
            )
            assert "work.idle_reminded" in json.dumps(inference.received_payloads[2])
            (failed,) = state.code_runs_of(answered.inference_id)
            assert not state.code_runs_of(reminded.inference_id)
            settled = _failed_code_run(state)
            assert state.code_run_end(failed.code_run_id) == settled
            assert _REASON in _stated_reason(settled)

            (left_open,) = state.open_work
            assert left_open.goal == "Find the record."
            assert left_open.phase is WorkPhase.ACTIVE


pytestmark = pytest.mark.contract_family("runtime.execution")
