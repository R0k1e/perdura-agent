"""Personal reads idle once explicitly delegated work is delivered and announced."""

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    converse,
    personal_context_id,
    post_directed_message,
)
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import code_tool_turn, configure_local_provider
from perdura.abi.context import ContextExecutionStatus
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.delegation import DELEGATION_SETTLED
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.kernel.context.scheduling.status import context_execution_status
from perdura.primitive.identities import ContextId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]

_CHILD_ROUTE = "instructions]\\nWrite the framework comparison."


async def test_a_delivered_and_forwarded_handoff_reads_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with GoalRoutedInferenceServer(
        (
            code_tool_turn(
                "Open the comparison Workspace.",
                'job = await workspace.open("Write the framework comparison.")',
            ),
            "The Workspace is open.",
            code_tool_turn(
                "Assign the comparison.",
                'item = await job.delegate("Compare two frameworks", done_when="The comparison file is ready to share.")',
            ),
            "The comparison is delegated.",
            code_tool_turn(
                "Tell the person and thank the Workspace.",
                """await me.dashboard.send("The comparison is ready.")
await job.send("Thanks, the person has it.")""",
            ),
            "The comparison is announced.",
        )
    ) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        inference.enqueue_for(_CHILD_ROUTE, "Ready for assigned work.")
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            runtime = server.services.runtime
            personal_id = await personal_context_id(host)
            await converse(host, personal_id, "Open a Workspace for the comparison")
            (workspace_id,) = runtime.state.contexts.descendant_context_ids(
                ContextId(personal_id)
            )
            opening = await wait_for_context_state(
                server,
                context_id=str(workspace_id),
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the Workspace's opening observation to settle",
            )
            assert not opening.work.items
            inference.enqueue_for(
                _CHILD_ROUTE,
                code_tool_turn(
                    "Complete the delegated comparison.",
                    """entry = next(row for row in me.context.state if row["kind"] == "work_item" and "Compare two frameworks" in row["text"])
item = me.get(entry["sources"][0])
path = me.agentdir / "framework-comparison.md"
path.write_text("# Comparison\\n")
await item.complete(title="Framework comparison", files=[str(path)])""",
                ),
            )
            inference.enqueue_for(_CHILD_ROUTE, "The comparison is complete.")
            inference.enqueue_for(_CHILD_ROUTE, "You're welcome.")
            await post_directed_message(
                host, personal_id, "Compare two frameworks for me."
            )
            settled = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: len(state.runs) == 3
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                what="Personal to receive exactly one delegated result and announce it",
            )
            child = await wait_for_context_state(
                server,
                context_id=str(workspace_id),
                predicate=lambda state: len(state.runs) == 3
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the Workspace to acknowledge thanks",
            )
            assert len(settled.code_runs.settled) == 3
            for code in settled.code_runs.settled:
                assert code.outcome is CodeRunOutcome.SUCCEEDED, (
                    code.traceback or code.detail
                )
            (completed,) = child.work.items
            assert completed.phase.value == "completed"
            assert len(child.results.versions) == 1
            assert len(settled.inbox.frames_named(DELEGATION_SETTLED)) == 1
            assert not settled.inbox.frames_named(CONTEXT_RESULT_DELIVERED)
            progress = await host.http.get(
                f"/ui-api/v1/contexts/{personal_id}/progress"
            )
            assert progress.status_code == 200, progress.text
            detail = progress.json()
            assert context_execution_status(settled) is ContextExecutionStatus.IDLE
            assert not detail["paused"]
            assert not detail["pending_requests"]
            assert detail["attention_run_id"] is None
            assert detail["code_execution"] is None
            assert detail["runs"] and all(
                run["phase"] == "succeeded" for run in detail["runs"]
            )
            history = await host.http.get(
                f"/ui-api/v1/contexts/{personal_id}/inferences"
            )
            assert history.status_code == 200, history.text
            rows = history.json()["items"]
            assert len(rows) == 3
            assert all(run["name_source"] is None for run in rows)
            assert not any("/" in run["name"] for run in rows)
            assert not settled.run_names
            assert inference.request_count == 10
            assert inference.exhausted_requests == 0
