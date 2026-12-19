"""A tools-only suspend parks; WakeNever results do not bounce the Task.

UNREAD-001: `plugin.tool-task.tool_result` stays WakeNever, and `unread_at_park` does
not start a Step from it.
"""

from __future__ import annotations

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import QueuedInferenceServer, execute_python_turn
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReasonKind
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

_SEARCH_THEN_SUSPEND_PROGRAM = execute_python_turn(
    "Searching recorded history, then suspending with nothing declared.",
    """history = await me.context.search("anything")
await suspend()""",
)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_step_that_searches_and_suspends_stays_waiting(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    inference = lane_inference.load((_SEARCH_THEN_SUSPEND_PROGRAM,))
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
        predicate=lambda snapshot: any(
            run.phase is RunPhase.WAITING for run in snapshot.runs
        ),
        what="the Context execution to suspend",
    )
    (run,) = snapshot.runs
    assert run.wait_reason is not None
    assert run.wait_reason.kind is RunWaitReasonKind.REQUESTED
    assert inference.request_count == 1


pytestmark = pytest.mark.contract_family("runtime.execution")
