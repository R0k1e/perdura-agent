"""A child Context receives its own opening brief over the shared workspace."""

from ast import literal_eval
from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import (
    first_step_full_context,
    permitted_workspace_context,
    post_directed_message,
)
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import headers, open_lane_host
from helpers.queued_inference import (
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
    scripted_inference,
)
from helpers.recorded_step import RecordedStepPrompt
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.result_delivered import CONTEXT_RESULT_DELIVERED
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
    WORKDIR_CONTRIBUTOR_ID,
)
from perdura.kernel.execution.opening_statement import (
    RunOpeningBriefStatement,
    RunOpeningBriefStatements,
)
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.contract_family("runtime.mailbox")


def _opening_statements(
    context: RecordedStepPrompt,
) -> dict[str, RunOpeningBriefStatement]:
    assert context.mailbox_items is not None
    return {
        statement.contributor_id: statement
        for item in context.mailbox_items
        if item.message.meta.name == RUN_OPENING_BRIEF
        for statement in RunOpeningBriefStatements.model_validate(
            {"statements": item.message.data["statements"]}
        ).statements
    }


@pytest.mark.anyio
async def test_each_context_receives_its_own_opening_brief_with_its_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace-guide"
    turns = (
        execute_python_turn(
            "Create a child over the shared workspace.",
            """from pathlib import Path
root = Path(me.workspace)
_ = (root / "parent.txt").write_text("parent file\\n", encoding="utf-8")
_ = (root / "child.txt").write_text("child workspace\\n", encoding="utf-8")
child = await agents.create("Inspect the shared workspace")
await suspend()""",
        ),
        execute_python_turn(
            "Observe the shared workspace.",
            """from pathlib import Path
observed = await show(path=Path(me.workspace) / "parent.txt")
assert observed["text"] == "parent file\\n"
answer = True""",
        ),
        execute_python_turn("Complete the child.", "return answer"),
        execute_python_turn(
            "The child finished.",
            'await me.mailbox[0][0].reply("The child finished")\nreturn',
        ),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            parent_id = await permitted_workspace_context(host)
            await post_directed_message(host, parent_id, "Create the child")
            parent = await wait_for_context_state(
                host_server_state(host.app),
                context_id=parent_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="the parent to create its child",
            )
            directory = host_server_state(host.app).services.runtime.state.contexts
            (child_id,) = (
                entry.intent.context_id
                for entry in directory.entries
                if entry.intent.parent_context_id == parent_id
            )
            observed_child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="the child to observe the shared workspace",
            )
            assert observed_child.steps[0].terminal is not None
            assert observed_child.steps[0].terminal.error is None
            child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: run_outcome(state).status
                is not RunOutcomeStatus.PENDING,
                what="the child Run to return",
            )
            assert run_outcome(child).output is True
            assert child.record.context_id != parent.record.context_id
            parent_context = await first_step_full_context(
                host, parent_id, str(parent.steps[0].run_id)
            )
            child_context = await first_step_full_context(
                host, child_id, str(child.steps[0].run_id)
            )
            parent_statements = _opening_statements(parent_context)
            child_statements = _opening_statements(child_context)
            assert parent_statements
            assert WORKDIR_CONTRIBUTOR_ID in child_statements
            assert set(child_statements[WORKDIR_CONTRIBUTOR_ID].subjects) == {
                "child.txt",
                "parent.txt",
            }
            assert parent_context.mailbox_items is not None
            assert child_context.mailbox_items is not None
            parent_briefs = {
                item.message.meta.message_id
                for item in parent_context.mailbox_items
                if item.message.meta.name == RUN_OPENING_BRIEF
            }
            child_briefs = {
                item.message.meta.message_id
                for item in child_context.mailbox_items
                if item.message.meta.name == RUN_OPENING_BRIEF
            }
            assert parent_briefs.isdisjoint(child_briefs)


@pytest.mark.anyio
async def test_native_child_observes_its_own_opening_and_shared_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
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
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the Workspace to create its own child",
            )
            (created_child,) = parent.code_runs.settled
            assert created_child.outcome is CodeRunOutcome.SUCCEEDED, (
                created_child.traceback
            )
            (child_id,) = runtime.state.contexts.descendant_context_ids(parent_id)
            child = await wait_for_context_state(
                server,
                context_id=str(child_id),
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.SUCCEEDED,
                what="the child Agent to observe the two shared files",
            )
            (read,) = child.code_runs.settled
            assert read.outcome is CodeRunOutcome.SUCCEEDED, (
                read.traceback or read.detail
            )
            assert read.value_excerpt is not None
            assert literal_eval(read.value_excerpt) == ["child.txt", "parent.txt"]
            (shown,) = child.code_runs.records[0].shown
            assert shown.path is not None and Path(shown.path).name == "parent.txt"
            assert shown.text == "parent file\n"
            assert parent.record.opened_message_id is not None
            assert child.record.opened_message_id is not None
            assert child.record.opened_message_id != parent.record.opened_message_id
            assert not parent.steps and not child.steps
            assert not parent.work.items and not child.work.items
            parent = await runtime.context_snapshot(parent_id)
            assert len(parent.runs) == 1
            assert not parent.inbox.frames_named(CONTEXT_RESULT_DELIVERED)
            assert inference.request_count == 4
            assert inference.exhausted_requests == 0
