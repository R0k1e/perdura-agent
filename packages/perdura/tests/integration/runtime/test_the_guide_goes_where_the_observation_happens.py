"""A child Context receives its own opening brief over the shared workspace."""

from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, run_outcome
from helpers.conversation_runs import (
    first_step_full_context,
    permitted_workspace_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.contracts.dashboard.steps import DashboardStepFullContextView
from perdura.kernel.execution.opening_brief import (
    RUN_OPENING_BRIEF,
    WORKDIR_CONTRIBUTOR_ID,
)
from perdura.kernel.execution.opening_statement import (
    RunOpeningBriefStatement,
    RunOpeningBriefStatements,
)

pytestmark = pytest.mark.contract_family("runtime.mailbox")


def _opening_statements(
    context: DashboardStepFullContextView,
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
