"""A failed public Run names who failed its root Task.

Each Run goes through the public HTTP plane with the real Job and the real
sandbox. The Agent's own taken `raise RunFailed` reports `run_failure` with
the Agent's reason; a provider fault the runtime ends the Task for reports
`infra_failure`; the consecutive-failure ceiling the configuration declares
reports `limit_killed`.

The Agent's claim and the limit-killed Run share one Host and run one
after another. The provider fault keeps a Host of its own, so its refused
request reaches no other Run.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.http_app import open_test_http_client, read_test_context_steps
from helpers.queued_inference import (
    ScriptedTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.sandbox_killing_inference import write_runtime_overlay
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.json import JsonObject
from perdura.sdk import (
    Client,
    ContextCompletionReport,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    ContextGoalErrorCode,
    ContextGoalStatus,
    IdempotencyKey,
)
from perdura.sdk import ContextId as SDKContextIdentity
from returns.result import Success

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.xdist_group("a-failed-run-names-who-failed-it"),
]

_OBSERVATION_KEY = "a-failed-run-names-who-failed-it"

_REASON = "the repository has issues disabled"

_TAKEN_CLAIM = execute_python_turn(
    "Ending the Task as failed.",
    f"""raise RunFailed("{_REASON}")""",
)

_SAME_FAILING_CODE = execute_python_turn(
    "Reading a file that is not there.",
    """raise LookupError("the same lookup fails every time")""",
)

_PROVIDER_REJECTS_THE_REQUEST = 401

# Each shared-Host Run's task and turns, in the order the Host runs them.
_SHARED_RUNS: dict[str, tuple[ScriptedTurn, ...]] = {
    "comment on the open issue": (_TAKEN_CLAIM,),
    "repeat one failing lookup": (_SAME_FAILING_CODE,) * 4,
}


async def _execute(client: Client, task: str) -> ContextCompletionReport:
    result_created = await client.contexts.create(
        ContextCreateRequest(
            goal=task, spec=ContextCreateSpec(model_id="fake-model", mcp_servers=())
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result_created, Success), result_created
    result = await wait_for_context_completion(
        client, SDKContextIdentity(result_created.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


async def _settled(
    client: Client, store_root: Path, task: str
) -> tuple[ContextCompletionReport, tuple[str, ...]]:
    """One public Run and the status of each Step its root Task took."""
    result = await _execute(client, task)
    steps = await read_test_context_steps(store_root, result.context_id)
    return result, tuple(step.status for step in steps)


async def _shared_runs(root: Path, monkeypatch: pytest.MonkeyPatch) -> JsonObject:
    root.mkdir(parents=True, exist_ok=True)
    store_root = root / "instance"
    observation: JsonObject = {}
    turns = tuple(turn for responses in _SHARED_RUNS.values() for turn in responses)
    write_runtime_overlay(
        store_root, {"step_execution": {"max_steps_without_progress": 3}}
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_test_http_client(store_root) as client:
            for task in _SHARED_RUNS:
                result, statuses = await _settled(client, store_root, task)
                observation[task] = {
                    "result": result.model_dump(mode="json"),
                    "statuses": list(statuses),
                }
    return observation


async def _shared_run(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, task: str
) -> tuple[ContextCompletionReport, tuple[str, ...]]:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _shared_runs(attempt_root, monkeypatch),
    )
    run = observation[task]
    assert isinstance(run, dict), task
    statuses = run["statuses"]
    assert isinstance(statuses, list), task
    return ContextCompletionReport.model_validate(run["result"]), tuple(
        map(str, statuses)
    )


@pytest.mark.anyio
async def test_an_agent_claimed_failure_reports_task_failure_with_its_reason(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHO-003: the Agent ended the Task by a raise that was taken; the message
    is the Agent's reason."""

    result, statuses = await _shared_run(
        module_temp_root, monkeypatch, "comment on the open issue"
    )

    assert result.status is ContextGoalStatus.FAILED, result
    assert result.error is not None
    assert result.error.code is ContextGoalErrorCode.RUN_FAILURE
    assert result.error.message == _REASON
    assert statuses == ("error",)


@pytest.mark.anyio
async def test_a_runtime_fault_reports_infra_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHO-006: the provider refused the request and the runtime ended the
    Task; the Agent never ran a line and no limit was reached."""

    store_root = tmp_path / "instance"
    async with scripted_inference(
        store_root, monkeypatch, (_PROVIDER_REJECTS_THE_REQUEST,)
    ):
        async with open_test_http_client(store_root) as client:
            result, statuses = await _settled(
                client, store_root, "work through a provider that rejects the request"
            )

    assert result.execution_status is ContextExecutionStatus.FAILED, result
    assert result.execution_error is not None
    assert result.execution_error.code is ContextGoalErrorCode.INFRA_FAILURE
    assert result.execution_error.message
    # A final system failure records the goal failed with that same cause.
    assert result.status is ContextGoalStatus.FAILED, result
    assert result.error is not None
    assert result.error.code is ContextGoalErrorCode.INFRA_FAILURE
    assert statuses == ("error",)


@pytest.mark.anyio
async def test_the_consecutive_failure_ceiling_reports_limit_killed(
    module_temp_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WHO-004: the Agent's code failed the same way, observing nothing new,
    until the declared no-progress limit ended the Run; the Agent claimed
    nothing and nothing broke."""

    result, statuses = await _shared_run(
        module_temp_root, monkeypatch, "repeat one failing lookup"
    )

    assert result.execution_status is ContextExecutionStatus.FAILED, result
    assert result.execution_error is not None
    assert result.execution_error.code is ContextGoalErrorCode.LIMIT_KILLED
    assert result.execution_error.message
    assert result.status is ContextGoalStatus.FAILED, result
    assert result.error is not None
    assert result.error.code is ContextGoalErrorCode.LIMIT_KILLED
    assert statuses == ("failed",) * 4
