"""A native history search ends without scheduling another inference."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

_SEARCH_THEN_SUSPEND_PROGRAM = code_tool_turn(
    "Searching recorded history.",
    'history = await me.get(me.context_id).search("anything")',
)


@pytest.mark.anyio
async def test_a_step_that_searches_and_suspends_stays_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    async with scripted_inference(
        tmp_path, monkeypatch, (_SEARCH_THEN_SUSPEND_PROGRAM, "No more to do.")
    ) as inference:
        async with open_lane_host(tmp_path) as host:
            state = host_server_state(host.app)
            started_result = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="search once then suspend with nothing declared",
                    spec=ContextCreateSpec(
                        model_id="fake-model",
                        mcp_servers=[],
                        sandbox=SandboxMode.FULL_ACCESS,
                    ),
                ),
                idempotency_key=IdempotencyKey("run:a-parked-task-has-a-waker"),
            )
            assert isinstance(started_result, Success), started_result
            started = started_result.unwrap()
            snapshot = await host.on_loop(
                wait_for_context_state,
                state,
                context_id=started.context_id,
                predicate=lambda snapshot: bool(snapshot.code_runs.settled)
                and any(
                    note.text == "No more to do." for note in snapshot.code_runs.notes
                ),
                what="the history search and inference to finish",
            )
            (code,) = snapshot.code_runs.settled
            assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback
            assert not snapshot.code_runs.pending
            assert inference.request_count == 2


pytestmark = pytest.mark.contract_family("runtime.execution")
