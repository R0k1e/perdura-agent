"""An Agent parked with nothing to await is idle, not waiting.

A bare `suspend()` registers no wait, so a personal Agent that had answered and
parked read "Waiting" with no subject. The Dashboard states an Agent idle
exactly when its park awaits only someone speaking, on every surface.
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
from perdura.abi.execution.run_phase import RunPhase
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


async def _states(host: LaneHost, context_id: str) -> tuple[bool, bool]:
    progress = await host.http.get(f"/ui-api/v1/contexts/{context_id}/progress")
    directory = await host.http.get("/ui-api/v1/workspaces")
    assert progress.status_code == 200, progress.text
    assert directory.status_code == 200, directory.text
    (listed,) = (
        item for item in directory.json()["items"] if item["context_id"] == context_id
    )
    return progress.json()["waits_only_for_reply"], listed["waits_only_for_reply"]


async def _settles_to(
    host: LaneHost, context_id: str, expected: tuple[bool, bool]
) -> None:
    observed = await _states(host, context_id)
    with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while observed != expected:
            await anyio.sleep(0.2)
            observed = await _states(host, context_id)
    assert observed == expected


async def test_a_park_awaiting_nothing_reads_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    async with scripted_inference(
        root,
        monkeypatch,
        (execute_python_turn("Answer and park.", "await suspend()"),),
    ):
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Answer and wait",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("a-park-awaiting-nothing"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            server = host_server_state(host.app)
            await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                what="the Agent to park with nothing to await",
            )
            await _settles_to(host, context_id, (True, True))


async def test_a_finished_inference_awaiting_nothing_reads_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "instance"
    answer = "Ready for the next message."
    async with scripted_inference(root, monkeypatch, (answer,)) as inference:
        async with open_lane_host(root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Answer and wait",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("a-finished-inference-awaiting-nothing"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: any(
                    note.text == answer for note in state.code_runs.notes
                ),
                what="the inference to finish without submitting work",
            )
            progress = await host.http.get(f"/ui-api/v1/contexts/{context_id}/progress")
            directory = await host.http.get("/ui-api/v1/workspaces")
            assert progress.status_code == 200, progress.text
            assert directory.status_code == 200, directory.text
            (listed,) = (
                item
                for item in directory.json()["items"]
                if item["context_id"] == context_id
            )
            detailed = progress.json()
            # A completed native inference reads idle on both surfaces. A
            # legacy parked Run needs the special waits_only_for_reply flag.
            assert [run["phase"] for run in detailed["runs"]] == ["succeeded"]
            assert listed["latest_run"]["phase"] == "succeeded"
            assert detailed["continuation_conditions"] == []
            assert detailed["pending_requests"] == []
            assert detailed["work_items"] == []
            assert detailed["attention_run_id"] is None
            assert detailed["code_execution"] is None
            assert listed["pending_request_count"] == 0
            assert listed["failed_run_count"] == 0
            assert listed["code_execution"] is None
            assert inference.request_count == 1
