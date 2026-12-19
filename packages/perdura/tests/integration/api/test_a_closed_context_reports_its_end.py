"""A closed Context tells every public observer and its parent that it ended.

A goal that returned keeps its value when Perdura reclaims its workspace. A
Context that someone else closed before its goal had an outcome reads as
closed: Personal, having closed its workspace, reads the closed fact from its
result(), and a public waiter is released when the person archives the
workspace above it.
"""

from pathlib import Path

import anyio
import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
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


async def _create(
    host: LaneHost, key: str, layer: AgentRole = AgentRole.WORKSPACE
) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="Finish the task once",
            spec=ContextCreateSpec(
                model_id=SCRIPTED_MODEL_ID, mcp_servers=[], layer=layer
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
    reason="The fixed provider program only returns a literal JSON object; it launches no process and acquires no dependency.",
)
@pytest.mark.anyio
async def test_a_returned_workspace_keeps_its_value_once_perdura_reclaims_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "returned"
    async with scripted_inference(
        root,
        monkeypatch,
        (execute_python_turn("Answer.", 'return {"answer": 42}'),),
    ):
        async with open_lane_host(root) as host:
            context_id = await _create(host, "returned")
            reports: dict[str, dict[str, object]] = {}

            async def wait(endpoint: str) -> None:
                reports[endpoint] = await _wait(host, context_id, endpoint)

            # Both waiters start right after creation, while the first Step boots.
            async with anyio.create_task_group() as group:
                group.start_soon(wait, "completion")
                group.start_soon(wait, "result")
            for report in reports.values():
                assert report["status"] == "returned", report
                assert report["output"] == {"answer": 42}, report
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: state.record.lifecycle
                is ContextLifecycle.CLOSED,
                what="Perdura reclaimed the returned workspace",
            )
            # Reclaim needs an outcome, so it never reads as closed.
            for endpoint in ("completion", "result"):
                report = await _wait(host, context_id, endpoint)
                assert report["status"] == "returned", report
                assert report["output"] == {"answer": 42}, report


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs open, close and read one workspace; none launches a process nor acquires dependencies.",
)
@pytest.mark.anyio
async def test_a_parent_that_closes_an_unfinished_child_reads_it_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Closing an Agent is Personal's management operation, so Personal is the
    # parent that opens the workspace and closes it before it has an outcome.
    root = tmp_path / "closed-child"
    async with scripted_inference(
        root,
        monkeypatch,
        (
            execute_python_turn(
                "Open a workspace and wait.",
                'helper = await workspace.open("Park until closed.")\nawait suspend()',
            ),
            execute_python_turn("Park.", "await suspend()"),
        ),
    ) as inference:
        async with open_lane_host(root) as host:
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Open a helper.")
            server = host_server_state(host.app)
            await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                what="Personal to park after opening its workspace",
            )
            directory = server.services.runtime.state.contexts
            (helper_id,) = [
                str(entry.intent.context_id)
                for entry in directory.entries
                if entry.intent.parent_context_id == ContextId(personal_id)
            ]
            await wait_for_context_state(
                server,
                context_id=helper_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                what="the workspace to park",
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Close the workspace and wait for its result.",
                    "await helper.close()\nawait suspend()",
                )
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Read the closed workspace.",
                    """try:
    await helper.result()
except OperationFailed as closed:
    assert closed.error.code == "context_closed", closed.error
else:
    raise RuntimeError("A closed workspace had a result")
# The workspace reads closed to its parent, as it does to the public result.
assert (await helper.state())["status"] == "closed"
return""",
                )
            )
            await post_directed_message(host, personal_id, "Stop the helper.")
            settled = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: inference.unserved_turns == 0
                and state.runs[-1].phase
                in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED},
                what="Personal woken by the closed workspace's readiness",
            )
            assert settled.runs[-1].phase is RunPhase.SUCCEEDED, settled.runs[-1]
            assert settled.runs[-1].error is None, settled.runs[-1]
            report = await _wait(host, helper_id, "result")
            assert report["status"] == "closed", report


@pytest.mark.anyio
async def test_an_archived_workspace_releases_its_parked_worker_waiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "archived"
    async with scripted_inference(
        root,
        monkeypatch,
        (execute_python_turn("Park until something arrives.", "await suspend()"),),
    ):
        async with open_lane_host(root) as host:
            worker_id = await _create(host, "archived", AgentRole.CHILD)
            parked = await wait_for_context_state(
                host_server_state(host.app),
                context_id=worker_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                what="the worker to park",
            )
            parent_id = str(parked.record.parent_context_id)
            lifecycle = await host.http.get(f"/api/v1/workspaces/{parent_id}/lifecycle")
            assert lifecycle.status_code == 200, lifecycle.text
            reports: dict[str, dict[str, object]] = {}

            async def wait(endpoint: str) -> None:
                reports[endpoint] = await _wait(host, worker_id, endpoint)

            async with anyio.create_task_group() as group:
                group.start_soon(wait, "completion")
                group.start_soon(wait, "result")
                await anyio.sleep(0.5)
                archived = await host.http.post(
                    f"/api/v1/workspaces/{parent_id}:archive",
                    json={"expected_revision": lifecycle.json()["revision"]},
                    headers=headers("archive", "archive"),
                )
                assert archived.status_code == 200, archived.text
            for report in reports.values():
                assert report["status"] == "closed", report
                assert report["output"] is None, report
