"""A failed public Run names who failed its root Task.

Each Run goes through the public HTTP plane with the real Job and the real
sandbox. The Agent's own taken `raise RunFailed` is an Agent-claimed failure
with the Agent's reason; a provider fault the runtime ends the Task for is a
system-terminal failure; the consecutive-failure ceiling the configuration
declares is a system-limit failure.

The Agent's claim and the limit-killed Run share one Host and run one
after another. The provider fault keeps a Host of its own, so its refused
request reaches no other Run.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
from helpers.context_completion import (
    RunOutcome,
    RunOutcomeStatus,
    wait_for_context_completion,
)
from helpers.http_app import open_test_http_client, read_test_context_steps
from helpers.queued_inference import (
    ScriptedTurn,
    execute_python_turn,
    scripted_inference,
)
from helpers.sandbox_killing_inference import write_runtime_overlay
from helpers.tool_sandbox_lane_support import observed_once
from perdura.abi.json import JsonObject
from perdura.kernel.run.failure import RunFailureClaimOrigin
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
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


async def _execute(client: Client, task: str) -> RunOutcome:
    result_created = await client.contexts.create(
        ContextCreateRequest(
            instructions=task,
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(f"run:{task}"),
    )
    assert isinstance(result_created, Success), result_created
    result = await wait_for_context_completion(
        client, SDKContextIdentity(result_created.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


@dataclass(frozen=True)
class _Failure:
    status: RunOutcomeStatus
    error: str | None
    failure_origin: RunFailureClaimOrigin | None


def _failure(result: RunOutcome) -> _Failure:
    return _Failure(result.status, result.error, result.failure_origin)


async def _settled(
    client: Client, store_root: Path, task: str
) -> tuple[RunOutcome, tuple[str, ...]]:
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
                    "status": result.status.value,
                    "error": result.error,
                    "failure_origin": None
                    if result.failure_origin is None
                    else result.failure_origin.value,
                    "statuses": list(statuses),
                }
    return observation


async def _shared_run(
    module_temp_root: Path, monkeypatch: pytest.MonkeyPatch, task: str
) -> tuple[_Failure, tuple[str, ...]]:
    observation = await observed_once(
        module_temp_root,
        _OBSERVATION_KEY,
        lambda attempt_root: _shared_runs(attempt_root, monkeypatch),
    )
    run = observation[task]
    assert isinstance(run, dict), task
    statuses = run["statuses"]
    assert isinstance(statuses, list), task
    error = run["error"]
    origin = run["failure_origin"]
    assert error is None or isinstance(error, str), task
    assert origin is None or isinstance(origin, str), task
    failure = _Failure(
        RunOutcomeStatus(str(run["status"])),
        error,
        None if origin is None else RunFailureClaimOrigin(origin),
    )
    return failure, tuple(map(str, statuses))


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

    assert result.status is RunOutcomeStatus.FAILED, result
    assert result.error is not None
    assert result.failure_origin is RunFailureClaimOrigin.AGENT_CLAIMED
    assert result.error == _REASON
    assert statuses == ("failed",)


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
            outcome, statuses = await _settled(
                client, store_root, "work through a provider that rejects the request"
            )
            result = _failure(outcome)

    assert result.status is RunOutcomeStatus.FAILED, result
    assert result.error
    assert result.failure_origin is RunFailureClaimOrigin.SYSTEM_TERMINAL
    assert statuses == ("failed",)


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

    assert result.status is RunOutcomeStatus.FAILED, result
    assert result.error
    assert result.failure_origin is RunFailureClaimOrigin.SYSTEM_LIMIT
    assert statuses == ("failed",) * 4
