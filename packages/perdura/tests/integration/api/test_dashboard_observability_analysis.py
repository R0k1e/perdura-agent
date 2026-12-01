"""Worker lane Host regression for canonical Run observability Tool statistics."""

from __future__ import annotations

import asyncio
from pathlib import Path
from threading import Event

import anyio
import pytest
from helpers.context_completion import wait_for_context_result
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    QueuedInferenceServer,
    configure_local_provider,
    execute_python_turn,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.sqlite_transaction import sqlite_transaction
from helpers.tool_sandbox_lane_support import execute_agent_program
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.infra.diagnostics.native_diagnostics_adapter import (
    LocalObservabilityReadAdapter,
)
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.instance.store_layout import instance_message_log_path
from perdura.infra.persistence.message_log.projection import PROJECTION_FORMAT
from perdura.primitive import identities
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
    """return report""",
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
    executions = await host.http.get(f"/ui-api/v1/contexts/{run.context_id}/runs")
    assert executions.status_code == 200, executions.text
    (execution,) = executions.json()["items"]
    execution_id = execution["run_id"]

    prompt_reads = []
    original_prompt = LocalObservabilityReadAdapter.recorded_prompt

    async def counted_prompt(self, **arguments):
        prompt_reads.append(arguments["operation"].operation_id)
        return await original_prompt(self, **arguments)

    monkeypatch.setattr(
        LocalObservabilityReadAdapter, "recorded_prompt", counted_prompt
    )
    response = await host.http.get(
        f"/ui-api/v1/contexts/{run.context_id}/runs/{execution_id}/observability"
    )
    response.raise_for_status()
    observation = response.json()
    summary = observation["summary"]
    rows = {row["name"]: row for row in summary["tools"]["by_name"]}

    assert summary["context_id"] == run.context_id
    assert summary["run_id"] == execution_id
    assert "man" in rows, observation
    assert summary["tools"]["call_count"] >= 3
    assert summary["tools"]["failed_count"] == 1
    assert rows["man"]["call_count"] == 2
    assert rows["show"]["failed_count"] == 1
    assert rows["show"]["p95_duration_ms"] >= 0
    assert (
        observation["steps"][0]["context"]["provider_messages"]["current"]["characters"]
        > 0
    )
    cold_reads = tuple(prompt_reads)
    repeated = await host.http.get(
        f"/ui-api/v1/contexts/{run.context_id}/runs/{execution_id}/observability"
    )
    repeated.raise_for_status()
    assert repeated.json()["summary"] == summary
    assert [step["context"] for step in repeated.json()["steps"]] == [
        step["context"] for step in observation["steps"]
    ]
    assert len(cold_reads) >= 2
    assert tuple(prompt_reads) == cold_reads
    original_capture = LocalObservabilityReadAdapter.read_snapshot

    async def unavailable(self, context_id, after):
        raise ContextRuntimeUnavailableError(context_id)

    monkeypatch.setattr(LocalObservabilityReadAdapter, "read_snapshot", unavailable)
    refused = await host.http.get(
        f"/ui-api/v1/contexts/{run.context_id}/runs/{execution_id}/observability"
    )
    assert refused.status_code == 503
    monkeypatch.setattr(
        LocalObservabilityReadAdapter, "read_snapshot", original_capture
    )
    recovered = await host.http.get(
        f"/ui-api/v1/contexts/{run.context_id}/runs/{execution_id}/observability"
    )
    recovered.raise_for_status()
    assert recovered.json()["summary"] == summary
    assert len(prompt_reads) == len(cold_reads)


class _HeldSteps(QueuedInferenceServer):
    def __init__(self):
        super().__init__(
            (
                execute_python_turn("Record the first value.", "value = 1"),
                execute_python_turn("Return the recorded value.", "return value"),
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


async def test_run_route_reuses_persisted_rows_after_restart_and_refuses_deleted_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompt_reads = []
    original_prompt = LocalObservabilityReadAdapter.recorded_prompt

    async def counted_prompt(self, **arguments):
        prompt_reads.append(arguments["operation"].operation_id)
        return await original_prompt(self, **arguments)

    monkeypatch.setattr(
        LocalObservabilityReadAdapter, "recorded_prompt", counted_prompt
    )
    with _HeldSteps() as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        try:
            async with open_lane_host(tmp_path) as host:
                started = await host.sdk.contexts.create(
                    ContextCreateRequest(
                        goal="Record and return one value.",
                        spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                    ),
                    idempotency_key=IdempotencyKey("incremental-run"),
                )
                assert isinstance(started, Success), started
                run = started.unwrap()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await inference.entered[0].wait()
                executions = await host.http.get(
                    f"/ui-api/v1/contexts/{run.context_id}/runs"
                )
                assert executions.status_code == 200, executions.text
                (execution,) = executions.json()["items"]
                execution_id = execution["run_id"]
                path = f"/ui-api/v1/contexts/{run.context_id}/runs/{execution_id}/observability"
                initial = await host.http.get(path)
                initial.raise_for_status()
                assert len(initial.json()["steps"]) == 1
                inference.release[0].set()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await inference.entered[1].wait()
                advanced = await host.http.get(path)
                advanced.raise_for_status()
                assert len(advanced.json()["steps"]) == 2
                assert advanced.json()["steps"][0]["terminal"]["kind"] == "completed"
                inference.release[1].set()
                execution_state = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=run.context_id,
                    predicate=lambda snapshot: bool(snapshot.runs)
                    and (
                        snapshot.runs[-1].phase is RunPhase.SUCCEEDED
                        or snapshot.runs[-1].phase
                        in {RunPhase.FAILED, RunPhase.CANCELLED}
                        or snapshot.record.goal_outcome is not None
                    ),
                    what="Context execution to reach SUCCEEDED",
                )
                assert execution_state.runs[-1].phase is RunPhase.SUCCEEDED, (
                    execution_state.runs[-1]
                )
                settled = await wait_for_context_result(
                    host.sdk, ContextId(run.context_id)
                )
                assert isinstance(settled, Success), settled
                final = await host.http.get(path)
                final.raise_for_status()
                assert final.json()["summary"]["status"] == "succeeded"
                assert (await host.http.get(path)).json()["summary"] == final.json()[
                    "summary"
                ]
            prompt_reads.clear()
            async with open_lane_host(tmp_path) as restarted:
                recovered = await restarted.http.get(path)
                recovered.raise_for_status()
                assert recovered.json()["summary"] == final.json()["summary"]
                assert [row["context"] for row in recovered.json()["steps"]] == [
                    row["context"] for row in final.json()["steps"]
                ]
                assert prompt_reads == []
            database = instance_message_log_path(tmp_path)
            with sqlite_transaction(database) as connection:
                saved = connection.execute(
                    "SELECT payload_json FROM run_projection WHERE context_id = ? AND run_id = ?",
                    (run.context_id, execution_id),
                ).fetchone()
                assert saved is not None
                connection.execute(
                    "UPDATE run_projection SET payload_sha256 = ? WHERE context_id = ? AND run_id = ?",
                    ("0" * 64, run.context_id, execution_id),
                )
            async with open_lane_host(tmp_path) as restarted:

                def positions():
                    result = []
                    for store in (
                        database,
                        context_store_path(
                            tmp_path, identities.ContextId(run.context_id)
                        ),
                    ):
                        with sqlite_transaction(store) as connection:
                            result.append(
                                connection.execute(
                                    "SELECT position FROM actor_state_root"
                                ).fetchone()
                            )
                    return result

                # The returned workspace is reclaimed when the Host starts; the
                # reclaim commits to the stores, so the positions are read only
                # after it has settled.
                await wait_for_context_state(
                    host_server_state(restarted.app),
                    context_id=str(run.context_id),
                    predicate=lambda current: current.record.lifecycle
                    is ContextLifecycle.CLOSED,
                    what="Perdura reclaimed the returned workspace",
                )
                before = positions()
                rebuilt = await restarted.http.get(path)
                rebuilt.raise_for_status()
                assert rebuilt.json()["summary"] == final.json()["summary"]
                assert len(prompt_reads) == 2
                assert positions() == before
                deleted = await restarted.http.post(
                    f"/api/v1/workspaces/{run.context_id}:delete",
                    headers={"Idempotency-Key": "delete-incremental-context"},
                    json={},
                )
                deleted.raise_for_status()
                assert (await restarted.http.get(path)).status_code == 410
                with sqlite_transaction(database) as connection:
                    retained = connection.execute(
                        "SELECT run_id FROM run_projection WHERE context_id = ?",
                        (run.context_id,),
                    ).fetchall()
                assert retained == []
                deleted_projection_format = PROJECTION_FORMAT.encode()
                assert database.read_bytes().count(deleted_projection_format) == 0
                wal = database.with_name(f"{database.name}-wal")
                assert (wal.read_bytes() if wal.exists() else b"").count(
                    deleted_projection_format
                ) == 0
        finally:
            for release in inference.release:
                release.set()


pytestmark = [pytestmark, pytest.mark.contract_family("public.api")]
