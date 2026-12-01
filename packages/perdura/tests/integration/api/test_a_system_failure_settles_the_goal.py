"""A goal ended by a system failure reads failed to every reader, with its cause.

A child whose provider refuses its request fails for a system reason: the
child's public result reads failed with `infra_failure`, and its parent's
`child.result()` raises with that same code. A sandbox failure the runtime
still replaces by itself is not such an end: a waiting completion read goes on
through it to the replacement's outcome.
"""

from pathlib import Path

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sandbox_killing_inference import write_runtime_overlay
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    AgentRole,
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")

_PROVIDER_REJECTS_THE_REQUEST = 401


async def _create(host: LaneHost, key: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="Finish the task once",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID, mcp_servers=[], layer=AgentRole.WORKSPACE
            ),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def _wait(host: LaneHost, context_id: str, endpoint: str) -> dict[str, object]:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        response = await host.http.get(
            f"/api/v1/contexts/{context_id}/{endpoint}",
            params={"wait_for_result": True},
        )
    assert response.status_code == 200, response.text
    return response.json()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs create one child Agent and read its result; none launches a process nor acquires dependencies.",
)
@pytest.mark.anyio
async def test_a_child_failed_by_its_provider_fails_its_parents_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "system-failed-child"
    async with scripted_inference(
        root,
        monkeypatch,
        (
            execute_python_turn(
                "Start a helper and wait for it.",
                'helper = await agents.create("Answer once.")\nawait suspend()',
            ),
            _PROVIDER_REJECTS_THE_REQUEST,
            execute_python_turn(
                "Read the failed helper.",
                """try:
    await helper.result()
except OperationFailed as failed:
    code = failed.error.code
else:
    raise RuntimeError("A failed helper had a result")""",
            ),
            execute_python_turn("Report the cause.", 'return {"code": code}'),
        ),
    ):
        async with open_lane_host(root) as host:
            workspace_id = await _create(host, "system-failed-child")
            parent = await _wait(host, workspace_id, "result")
            assert parent["status"] == "returned", parent
            assert parent["output"] == {"code": "infra_failure"}, parent
            server = host_server_state(host.app)
            (helper_id,) = [
                str(entry.intent.context_id)
                for entry in server.services.runtime.state.contexts.entries
                if str(entry.intent.parent_context_id) == workspace_id
            ]
            child = await _wait(host, helper_id, "result")
            assert child["status"] == "failed", child
            assert isinstance(child["error"], dict), child
            assert child["error"]["code"] == "infra_failure", child
            # Failed work stays: the returned workspace is not reclaimed with its
            # failed helper in it.
            for context_id in (workspace_id, helper_id):
                current = server.services.runtime.resident_state(ContextId(context_id))
                assert current.record.lifecycle is ContextLifecycle.OPEN, current.record


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs kill their own sandbox and then return a literal; none launches a process nor acquires dependencies.",
)
@pytest.mark.anyio
async def test_a_recoverable_sandbox_failure_does_not_end_a_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "recovered-sandbox"
    # The first loss follows the creation, so it is progress; the second
    # repeats it with nothing new and, at a limit of one, ends the execution
    # with its sandbox failed, which system recovery then replaces.
    write_runtime_overlay(
        root,
        {
            "step_execution": {
                "max_steps_without_progress": 1,
                "max_system_recovery_restarts": 1,
            }
        },
    )
    death = execute_python_turn(
        "Lose the sandbox.",
        "import os\nimport signal\nos.kill(os.getpid(), signal.SIGKILL)",
    )
    async with scripted_inference(
        root,
        monkeypatch,
        (
            death,
            death,
            execute_python_turn("Answer after recovery.", 'return {"answer": 42}'),
        ),
    ):
        async with open_lane_host(root) as host:
            context_id = await _create(host, "recovered-sandbox")
            report = await _wait(host, context_id, "completion")
            assert report["status"] == "returned", report
            assert report["output"] == {"answer": 42}, report
            settled = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: state.record.goal_outcome is not None,
                what="the recovered execution's return",
            )
            failed, recovered = settled.runs[-2:]
            assert failed.phase is RunPhase.FAILED, failed
            assert recovered.invocation.recovery_of == failed.invocation.run_id
