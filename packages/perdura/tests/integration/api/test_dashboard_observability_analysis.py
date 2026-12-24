"""Worker lane Host regression for canonical Run observability Tool statistics."""

from __future__ import annotations

import asyncio
from pathlib import Path
from threading import Event

import anyio
import pytest
from helpers.context_completion import (
    wait_for_store_completion,
)
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
    return_expression,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import execute_agent_program
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.diagnostics.native_diagnostics_adapter import (
    LocalObservabilityReadAdapter,
)
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = pytest.mark.asyncio(loop_scope="session")

_INFO_AND_FAILED_TOOL_PROGRAM = execute_python_turn(
    "Executing the observability analysis case.",
    """from pathlib import Path

info_text = await man("wiki")
second_info_text = await man("wiki")
try:
    await show(path=str(Path(me.workspace) / "missing-observability-file.txt"))
except BaseException as error:
    failed_tool_type = type(error).__name__
else:
    failed_tool_type = "no failure"

report = {
    "failed_tool_type": failed_tool_type,
}""",
)

# A return is its own block: the Step that calls the
# Tools cannot also return, so the report it bound is returned by the next
# Step. The intent line before the fence is required -- INTENT-LINE-002
# retries a fenced block that has none until the acceptance budget exhausts.
_RETURN_REPORT_PROGRAM = execute_python_turn(
    "Returning the report the previous Step observed.",
    return_expression("report"),
)


async def test_observability_query_uses_canonical_visible_info_tool_call(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduce the syscall-derived Tool projection through real boundaries."""
    lane_inference.load((_INFO_AND_FAILED_TOOL_PROGRAM, _RETURN_REPORT_PROGRAM))
    run = await execute_agent_program(
        host.sdk,
        "run observability canonical Tool analysis",
    )
    assert run.output == {
        "failed_tool_type": "OperationFailed",
    }
    executions = await host.http.get(f"/ui-api/v1/contexts/{run.context_id}/inferences")
    assert executions.status_code == 200, executions.text
    (execution,) = executions.json()["items"]
    execution_id = execution["inference_id"]

    response = await host.http.get(
        f"/ui-api/v1/contexts/{run.context_id}/inferences/{execution_id}/observability"
    )
    response.raise_for_status()
    observation = response.json()
    summary = observation["summary"]
    rows = {row["name"]: row for row in summary["operations"]["by_name"]}

    assert summary["context_id"] == run.context_id
    assert summary["inference_id"] == execution_id
    assert "man" in rows, observation
    assert summary["operations"]["call_count"] >= 3
    assert summary["operations"]["failed_count"] == 1
    assert rows["man"]["call_count"] == 2
    assert rows["show"]["failed_count"] == 1
    assert rows["show"]["p95_duration_ms"] >= 0
    assert summary["code_run_count"] == 2
    assert summary["failed_code_run_count"] == 0

    async def unavailable(self, context_id):
        raise ContextRuntimeUnavailableError(context_id)

    with monkeypatch.context() as patch:
        patch.setattr(LocalObservabilityReadAdapter, "snapshot", unavailable)
        refused = await host.http.get(
            f"/ui-api/v1/contexts/{run.context_id}/inferences/{execution_id}/observability"
        )
        assert refused.status_code == 503
    recovered = await host.http.get(
        f"/ui-api/v1/contexts/{run.context_id}/inferences/{execution_id}/observability"
    )
    recovered.raise_for_status()
    assert recovered.json()["summary"] == summary


class _HeldSteps(QueuedInferenceServer):
    def __init__(self):
        super().__init__(
            (
                execute_python_turn("Record the first value.", "value = 1"),
                execute_python_turn(
                    "Return the recorded value.", return_expression("value")
                ),
            )
        )
        self.loop = asyncio.get_running_loop()
        self.entered = (asyncio.Event(), asyncio.Event())
        self.release = (Event(), Event())
        self.turn = 0

    def _select_response(self):
        index = self.turn
        self.turn += 1
        if index < 2:
            self.loop.call_soon_threadsafe(self.entered[index].set)
            if not self.release[index].wait(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                raise RuntimeError("Test did not release scripted inference")
        return super()._select_response()


async def test_inference_route_survives_a_restart_and_refuses_a_deleted_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _HeldSteps() as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        try:
            async with open_lane_host(tmp_path) as host:
                started = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        instructions="Record and return one value.",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("incremental-run"),
                )
                assert isinstance(started, Success), started
                run = started.unwrap()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await inference.entered[0].wait()
                executions = await host.http.get(
                    f"/ui-api/v1/contexts/{run.context_id}/inferences"
                )
                assert executions.status_code == 200, executions.text
                (execution,) = executions.json()["items"]
                execution_id = execution["inference_id"]
                path = f"/ui-api/v1/contexts/{run.context_id}/inferences/{execution_id}/observability"
                initial = await host.http.get(path)
                initial.raise_for_status()
                assert initial.json()["summary"]["code_run_count"] == (
                    0 if native_execution() else 1
                )
                inference.release[0].set()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await inference.entered[1].wait()
                advanced = await host.http.get(path)
                advanced.raise_for_status()
                assert advanced.json()["summary"]["code_run_count"] == (
                    1 if native_execution() else 2
                )
                inference.release[1].set()
                execution_state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=run.context_id,
                    predicate=lambda snapshot: bool(inference_read_facts(snapshot))
                    and snapshot.code_runs.active_inference() is None
                    and inference_read_facts(snapshot)[-1].phase
                    in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED},
                    what="the inference settling",
                )
                last = inference_read_facts(execution_state)[-1]
                assert last.phase is RunPhase.SUCCEEDED, last
                settled = await wait_for_store_completion(
                    host.store_root, ContextId(run.context_id)
                )
                assert isinstance(settled, Success), settled
                final = await host.http.get(path)
                final.raise_for_status()
                assert final.json()["summary"]["status"] == "succeeded"
                assert (await host.http.get(path)).json()["summary"] == final.json()[
                    "summary"
                ]
            async with open_lane_host(tmp_path) as restarted:
                recovered = await restarted.http.get(path)
                recovered.raise_for_status()
                assert recovered.json()["summary"] == final.json()["summary"]
            async with open_lane_host(tmp_path) as restarted:
                # The Step path reclaims a returned workspace when the Host
                # starts. Native workspaces stay open until a person archives
                # them, so settle that same lifecycle boundary explicitly.
                if native_execution():
                    detail = await restarted.http.get(
                        f"/ui-api/v1/contexts/{run.context_id}"
                    )
                    detail.raise_for_status()
                    archived = await restarted.http.post(
                        f"/api/v1/workspaces/{run.context_id}:archive?wait_for_archived=true",
                        json={"expected_revision": detail.json()["revision"]},
                        headers={"Idempotency-Key": "archive-incremental-context"},
                    )
                    assert archived.status_code == 200, archived.text
                await wait_for_context_state(
                    host_server_state(restarted.app),
                    context_id=str(run.context_id),
                    predicate=lambda current: current.record.lifecycle
                    is ContextLifecycle.CLOSED,
                    what="Perdura reclaimed the returned workspace",
                )
                deleted = await restarted.http.post(
                    f"/api/v1/workspaces/{run.context_id}:delete",
                    headers={"Idempotency-Key": "delete-incremental-context"},
                    json={},
                )
                deleted.raise_for_status()
                assert (await restarted.http.get(path)).status_code == 410
        finally:
            for release in inference.release:
                release.set()


pytestmark = [pytestmark, pytest.mark.contract_family("public.api")]
