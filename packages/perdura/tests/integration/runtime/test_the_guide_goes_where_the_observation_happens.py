"""A child Context receives its own opening brief over the shared workspace."""

from ast import literal_eval
from pathlib import Path

import pytest
from helpers.context_view import ContextView, view_context
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import code_tool_turn, configure_local_provider
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.mailbox")


def _succeeded(state: ContextView) -> bool:
    facts = state.inference_facts
    return bool(facts) and facts[-1].phase is RunPhase.SUCCEEDED


@pytest.mark.anyio
async def test_native_child_observes_its_own_opening_and_shared_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    child_route = "instructions]\\nInspect the shared native workspace."
    with GoalRoutedInferenceServer(
        (
            code_tool_turn(
                "Create a child over the shared workspace.",
                """(me.workspace / "parent.txt").write_text("parent file\\n")
(me.workspace / "child.txt").write_text("child workspace\\n")
child = await agents.create("Inspect the shared native workspace.")""",
            ),
            "The helper is created.",
        )
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        inference.enqueue_for(
            child_route,
            code_tool_turn(
                "Observe the shared workspace from the child.",
                """assert me.instructions == "Inspect the shared native workspace."
entries = sorted(path.name for path in me.workspace.iterdir())
assert entries == ["child.txt", "parent.txt"]
observed = await show(path=me.workspace / "parent.txt")
assert observed["text"] == "parent file\\n"
entries""",
            ),
        )
        inference.enqueue_for(child_route, "The shared files are visible.")
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            runtime = server.services.runtime
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": "Prepare the shared workspace.",
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
                headers=headers("native-workspace-guide", "native-workspace-guide"),
            )
            assert created.status_code == 200, created.text
            parent_id = ContextId(str(created.json()["context_id"]))
            parent = await wait_for_context_state(
                server,
                context_id=str(parent_id),
                predicate=_succeeded,
                what="the Workspace to create its own child",
            )
            (created_child,) = parent.code_run_ends
            assert created_child.outcome is CodeRunOutcome.SUCCEEDED, (
                created_child.traceback
            )
            (child_id,) = runtime.state.contexts.descendant_context_ids(parent_id)
            child = await wait_for_context_state(
                server,
                context_id=str(child_id),
                predicate=_succeeded,
                what="the child Agent to observe the two shared files",
            )
            (read,) = child.code_run_ends
            assert read.outcome is CodeRunOutcome.SUCCEEDED, (
                read.traceback or read.detail
            )
            assert read.value_excerpt is not None
            assert literal_eval(read.value_excerpt) == ["child.txt", "parent.txt"]
            (shown,) = child.code_runs[0].shown
            assert shown.path is not None and Path(shown.path).name == "parent.txt"
            assert shown.text == "parent file\n"
            assert parent.record.opened_message_id is not None
            assert child.record.opened_message_id is not None
            assert child.record.opened_message_id != parent.record.opened_message_id
            assert not parent.work_items and not child.work_items
            parent = await view_context(runtime, parent_id)
            assert len(parent.inference_facts) == 1
            assert not parent.inputs_named(CONTEXT_RESULT_DELIVERED)
            assert inference.request_count == 4
            assert inference.exhausted_requests == 0
