"""Native CodeRun AgentHandles read the canonical authorized Context snapshot."""

from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    ExecutePythonTurn,
    code_tool_turn,
    configure_local_provider,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Insert only the created Context's committed opening Message id into the fixed state setup program.",
)
def _setup_child(opening_id: str) -> ExecutePythonTurn:
    return code_tool_turn(
        "Register one timer and publish the initial file.",
        f"""timer = await events.subscribe(source=events.source.timer.every(86400.0, max_fires=3))
report = await work.create(
    "Keep the report", refs=[{opening_id!r}], done_when="The state report exists.",
)
await report.start()
(me.agentdir / "first.md").write_text("first state")
await report.complete(title="Initial state", files=[str(me.agentdir / "first.md")])""",
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Insert only the unrelated Context id into a fixed pair of authorized-object refusal probes.",
)
def _refuse_unrelated(context_id: str) -> ExecutePythonTurn:
    return code_tool_turn(
        "Refuse an unrelated Context's state through both object entrances.",
        f"""from perdura.abi.tool.agent_handle import AgentHandle
for lookup in [lambda: me.get({context_id!r}), lambda: AgentHandle(context_id={context_id!r})]:
    try:
        unrelated = lookup()
        await unrelated.state()
    except OperationFailed as failure:
        assert failure.error.category.value == "policy"
        assert failure.error.code == "context_access_denied"
    else:
        raise AssertionError("An unrelated Agent's state was admitted")""",
    )


def _assert_successful_code(state: ContextState, count: int) -> None:
    assert len(state.code_runs.settled) == count
    for code in state.code_runs.settled:
        assert code.outcome is CodeRunOutcome.SUCCEEDED, code.traceback or code.detail


@pytest.mark.anyio
async def test_code_reads_current_agent_state_without_widening_authority(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    child_route = "instructions]\\nKeep the state report."
    with GoalRoutedInferenceServer(
        (
            code_tool_turn(
                "Open a Workspace.",
                'child = await workspace.open("Keep the state report.")',
            ),
            "The Workspace is open.",
        )
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        inference.enqueue_for(child_route, "Ready for assigned work.")
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            runtime = server.services.runtime
            personal_id = await personal_context_id(host)
            await converse(host, personal_id, "Open the state report Workspace")
            parent = await runtime.context_snapshot(ContextId(personal_id))
            _assert_successful_code(parent, 1)
            (child_id,) = runtime.state.contexts.descendant_context_ids(
                ContextId(personal_id)
            )
            child = await wait_for_context_state(
                server,
                context_id=str(child_id),
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase is RunPhase.SUCCEEDED,
                what="the Workspace's opening observation to settle without assigned work",
            )
            assert not child.work.items
            assert not child.code_runs.records
            assert child.record.opened_message_id is not None
            inference.enqueue_for(
                child_route, _setup_child(str(child.record.opened_message_id))
            )
            inference.enqueue_for(
                child_route, "The first file and its timer are ready."
            )
            await converse(host, str(child_id), "Set up the report")
            child = await runtime.context_snapshot(child_id)
            _assert_successful_code(child, 1)
            assert len(child.results.versions) == 1
            parent = await runtime.context_snapshot(ContextId(personal_id))
            assert len(inference_read_facts(parent)) == 1
            assert not parent.inbox.frames_named(CONTEXT_RESULT_DELIVERED)
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            runtime = server.services.runtime
            assert runtime.contexts.history_loads(child_id) == 0
            inference.enqueue_response(
                code_tool_turn(
                    "Read the child's initial canonical snapshot.",
                    """frozen = await child.state()
assert frozen["instructions"] == "Keep the state report."
assert frozen["lifecycle"] == "open"
(work,) = [row for row in frozen["plan"] if row["goal"] == "Keep the report"]
assert work["phase"] == "completed"
(active,) = [row for row in frozen["active_subscriptions"] if row["origin"] == "agent"]
assert active["next_fire_at"] is not None
assert frozen["latest_result"]["title"] == "Initial state"
assert [row["name"] for row in frozen["latest_result"]["resources"]] == ["first.md"]
resolved = me.get(child.context_id)
assert resolved.parent_context_id == me.context_id
assert await resolved.state() == frozen""",
                )
            )
            inference.enqueue_response("The initial snapshot is recorded.")
            await converse(host, personal_id, "Read the initial state")
            parent = await runtime.context_snapshot(ContextId(personal_id))
            _assert_successful_code(parent, 2)
            assert runtime.contexts.history_loads(child_id) == 0
            inference.enqueue_for(
                child_route,
                code_tool_turn(
                    "Cancel the timer and replace the delivered file.",
                    """await events.unsubscribe(timer.subscription_id)
await report.start()
(me.agentdir / "revised.md").write_text("updated state")
await report.complete(title="Updated state", files=[str(me.agentdir / "revised.md")])""",
                ),
            )
            inference.enqueue_for(child_route, "The report is updated.")
            await converse(host, str(child_id), "Revise the report")
            child = await runtime.context_snapshot(child_id)
            _assert_successful_code(child, 2)
            parent = await runtime.context_snapshot(ContextId(personal_id))
            assert len(inference_read_facts(parent)) == 2
            assert not parent.inbox.frames_named(CONTEXT_RESULT_DELIVERED)
            inference.enqueue_response(
                code_tool_turn(
                    "Refresh the snapshot while retaining the prior read.",
                    """fresh = await child.state()
assert fresh["instructions"] == frozen["instructions"]
assert [row for row in fresh["active_subscriptions"] if row["origin"] == "agent"] == []
assert fresh["latest_result"]["title"] == "Updated state"
assert [row["name"] for row in fresh["latest_result"]["resources"]] == ["revised.md"]
assert [row for row in frozen["active_subscriptions"] if row["origin"] == "agent"] == [active]
assert frozen["latest_result"]["title"] == "Initial state"
assert (await me.get(child.context_id).state()) == fresh""",
                )
            )
            inference.enqueue_response("The updated snapshot is recorded.")
            await converse(host, personal_id, "Read the updated state")
            parent = await runtime.context_snapshot(ContextId(personal_id))
            _assert_successful_code(parent, 3)
            inference.enqueue_response("The unrelated Workspace is idle.")
            unrelated = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": "An unrelated workspace.",
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
                headers=headers("unrelated-state", "unrelated-state"),
            )
            assert unrelated.status_code == 200, unrelated.text
            unrelated_id = str(unrelated.json()["context_id"])
            await wait_for_context_state(
                server,
                context_id=unrelated_id,
                predicate=lambda state: bool(inference_read_facts(state))
                and inference_read_facts(state)[-1].phase is RunPhase.SUCCEEDED,
                what="the unrelated Context's initial inference to settle",
            )
            inference.enqueue_for(child_route, _refuse_unrelated(unrelated_id))
            inference.enqueue_for(child_route, "Unrelated state access is refused.")
            await converse(host, str(child_id), "Check unrelated state access")
            child = await runtime.context_snapshot(child_id)
            _assert_successful_code(child, 3)
            assert inference.request_count == 14
            assert inference.exhausted_requests == 0
