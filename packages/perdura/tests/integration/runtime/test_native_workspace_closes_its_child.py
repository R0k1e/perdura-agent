"""A native Workspace can close its own child through a retained AgentHandle."""

from pathlib import Path

import pytest
from helpers.conversation_runs import converse
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import code_tool_turn, configure_local_provider
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


def _last_inference_succeeded(state: ContextState) -> bool:
    facts = inference_read_facts(state)
    return bool(facts) and facts[-1].phase is RunPhase.SUCCEEDED


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed programs create and close an Agent and subscribe to a timer.",
)
@pytest.mark.anyio
async def test_a_workspace_closes_its_child_using_a_retained_handle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    child_route = "instructions]\\nKeep a timer until closed."
    with GoalRoutedInferenceServer(
        (
            code_tool_turn(
                "Create a helper Agent.",
                'helper = await agents.create("Keep a timer until closed.")',
            ),
            "The helper exists.",
        )
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        inference.enqueue_for(child_route, "Ready for assigned work.")
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            runtime = server.services.runtime
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": "Manage the helper.",
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
                headers=headers("close-child", "close-child"),
            )
            assert created.status_code == 200, created.text
            parent_id = ContextId(str(created.json()["context_id"]))
            parent = await wait_for_context_state(
                server,
                context_id=str(parent_id),
                predicate=_last_inference_succeeded,
                what="the Workspace to retain its newly created child Handle",
            )
            (opened,) = parent.code_runs.settled
            assert opened.outcome is CodeRunOutcome.SUCCEEDED, opened.traceback
            (child_id,) = runtime.state.contexts.descendant_context_ids(parent_id)
            await wait_for_context_state(
                server,
                context_id=str(child_id),
                predicate=_last_inference_succeeded,
                what="the child Agent to finish its opening observation",
            )
            inference.enqueue_for(
                child_route,
                code_tool_turn(
                    "Keep the child open with a timer.",
                    "timer = await events.subscribe(source=events.source.timer.every(86400.0, max_fires=3))",
                ),
            )
            inference.enqueue_for(child_route, "The timer is active.")
            await converse(host, str(child_id), "Register the timer")
            child = await runtime.context_snapshot(child_id)
            (registered,) = child.code_runs.settled
            assert registered.outcome is CodeRunOutcome.SUCCEEDED, registered.traceback
            assert child.record.lifecycle is ContextLifecycle.OPEN

            inference.enqueue_response(
                code_tool_turn(
                    "Close the child through the retained Handle.",
                    """closed = await helper.close()
assert closed["lifecycle"] in {"closing", "closed"}, closed""",
                )
            )
            inference.enqueue_response("The child closure was accepted.")
            await converse(host, str(parent_id), "Close the helper")
            parent = await runtime.context_snapshot(parent_id)
            assert parent.record.lifecycle is ContextLifecycle.OPEN
            assert len(parent.code_runs.settled) == 2
            for code in parent.code_runs.settled:
                assert code.outcome is CodeRunOutcome.SUCCEEDED, (
                    code.traceback or code.detail
                )
            await wait_for_context_state(
                server,
                context_id=str(child_id),
                predicate=lambda state: state.record.lifecycle
                is ContextLifecycle.CLOSED,
                what="the owned child Agent to read closed",
            )
            assert inference.request_count == 7
            assert inference.exhausted_requests == 0
