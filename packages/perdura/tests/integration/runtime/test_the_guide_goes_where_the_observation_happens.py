"""A child Context receives its own input and shared workspace observations."""

from pathlib import Path

import pytest
from helpers.context_completion import wait_for_context_result
from helpers.conversation_runs import (
    converse,
    first_step_full_context,
    permitted_personal_context,
    permitted_workspace_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.contracts.dashboard.steps import DashboardStepFullContextView
from perdura.kernel.execution.opening_brief import (
    DECLARED_INPUTS_CONTRIBUTOR_ID,
    RUN_OPENING_BRIEF,
    WORKDIR_CONTRIBUTOR_ID,
)
from perdura.kernel.execution.opening_statement import (
    RunOpeningBriefStatement,
    RunOpeningBriefStatements,
)
from perdura.sdk import ContextId as SdkContextId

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
async def test_each_context_receives_its_own_opening_brief_with_its_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "input-guide"
    turns = (
        execute_python_turn(
            "Create an independent child with an input and shared workspace.",
            """from pathlib import Path
root = Path(me.workspace)
_ = (root / "declared.txt").write_text("declared input\\n", encoding="utf-8")
_ = (root / "child.txt").write_text("child workspace\\n", encoding="utf-8")
child = await agents.create(
    "Inspect the declared input and shared workspace",
    returns=bool,
    files=[str(root / "declared.txt")],
)
await suspend()""",
        ),
        execute_python_turn(
            "Observe the child result.",
            """from pathlib import Path
attachments = [attachment for item in me.mailbox[me.step] for attachment in item.gist.get("attachments", [])]
assert len(attachments) == 1
input_path = Path(attachments[0]["path"])
assert input_path.is_absolute()
assert input_path.read_bytes() == b"declared input\\n"
observed = await show(path=input_path)
assert observed["text"] == "declared input\\n"
answer = True
print(answer)""",
        ),
        execute_python_turn("Complete the child goal.", "return answer"),
        execute_python_turn(
            "Read the child result.",
            "answer = await child.result()\nassert answer is True\n"
            'await me.mailbox[0][0].reply("Read the child result")\nreturn',
        ),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            parent_id = await permitted_workspace_context(host)
            await post_directed_message(host, parent_id, "Create the child with inputs")
            parent = await wait_for_context_state(
                host_server_state(host.app),
                context_id=parent_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="the parent to create its child with declared inputs",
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
                what="the child to observe its declared attachment",
            )
            assert observed_child.steps[0].terminal is not None
            assert observed_child.steps[0].terminal.error is None
            result = await wait_for_context_result(host.sdk, SdkContextId(child_id))
            assert result.unwrap().output is True
            child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: state.record.goal_outcome is not None,
                what="the child goal to commit its result",
            )
            assert child.record.context_id != parent.record.context_id
            (input_resource,) = child.record.goal_signature.inputs
            resource = await host.sdk.files.read_resource(
                SdkContextId(child_id), str(input_resource)
            )
            assert resource.unwrap().content == b"declared input\n"
            parent_context = await first_step_full_context(
                host, parent_id, str(parent.steps[0].run_id)
            )
            child_context = await first_step_full_context(
                host, child_id, str(child.steps[0].run_id)
            )
            parent_statements = _opening_statements(parent_context)
            child_statements = _opening_statements(child_context)
            assert parent_statements
            assert {DECLARED_INPUTS_CONTRIBUTOR_ID, WORKDIR_CONTRIBUTOR_ID} <= set(
                child_statements
            )
            assert child_statements[DECLARED_INPUTS_CONTRIBUTOR_ID].subjects == ()
            assert set(child_statements[WORKDIR_CONTRIBUTOR_ID].subjects) == {
                "child.txt",
                "declared.txt",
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


async def _personal_told(host: LaneHost, personal_id: str, *, runs: int) -> None:
    """Personal ends the turn its workspace's latest outcome started."""

    await wait_for_context_state(
        host_server_state(host.app),
        context_id=personal_id,
        predicate=lambda state: len(state.runs) == runs
        and state.runs[-1].phase is RunPhase.SUCCEEDED,
        what="Personal to end its turn on the workspace's latest outcome",
    )


@pytest.mark.anyio
async def test_personal_files_reach_an_independent_workspace_as_declared_resources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "independent-input-guide"
    turns = (
        execute_python_turn(
            "Open an independent workspace with a Personal file.",
            """from pathlib import Path
source = Path(me.agentdir) / "declared.txt"
_ = source.write_text("personal input\\n", encoding="utf-8")
child = await workspace.open("Inspect the declared input", files=[str(source)])
await suspend()""",
        ),
        execute_python_turn(
            "Observe the independent workspace.",
            """from pathlib import Path
assert not (Path(me.workspace) / "declared.txt").exists()
attachments = [attachment for item in me.mailbox[me.step] for attachment in item.gist.get("attachments", [])]
assert len(attachments) == 1
input_path = Path(attachments[0]["path"])
assert input_path.is_absolute()
assert input_path.read_bytes() == b"personal input\\n"
observed = await show(path=input_path)
assert observed["text"] == "personal input\\n"
""",
        ),
        execute_python_turn("Complete the independent workspace.", "return"),
        execute_python_turn(
            "Complete Personal after workspace notification.", "return"
        ),
        execute_python_turn(
            "Reopen the workspace conversation.",
            'assert input_path.read_bytes() == b"personal input\\n"\ninput_path.unlink()\nreturn',
        ),
        # Each later outcome of the reopened workspace reaches Personal too.
        execute_python_turn(
            "Complete Personal after the second workspace notification.", "return"
        ),
        execute_python_turn(
            "Read the restored attachment after Host restart.",
            'assert input_path.read_bytes() == b"personal input\\n"\nreturn',
        ),
        execute_python_turn(
            "Complete Personal after the third workspace notification.", "return"
        ),
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            personal_id = await permitted_personal_context(host)
            await post_directed_message(host, personal_id, "Open with declared input")
            personal = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="Personal to provision the independent workspace",
            )
            directory = host_server_state(host.app).services.runtime.state.contexts
            (child_id,) = (
                entry.intent.context_id
                for entry in directory.entries
                if str(entry.intent.parent_context_id) == personal_id
            )
            child = await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=lambda state: bool(state.steps)
                and state.steps[0].terminal is not None,
                what="the independent workspace to inspect its declared attachment",
            )
            assert child.steps[0].terminal is not None
            assert child.steps[0].terminal.error is None
            (input_resource,) = child.record.goal_signature.inputs
            resource = await host.sdk.files.read_resource(
                SdkContextId(child_id), str(input_resource)
            )
            assert resource.unwrap().content == b"personal input\n"
            child_context = await first_step_full_context(
                host, child_id, str(child.steps[0].run_id)
            )
            statements = _opening_statements(child_context)
            assert DECLARED_INPUTS_CONTRIBUTOR_ID in statements
            assert personal.record.context_id != child.record.context_id
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                # Personal's goal never settles; its turn on the notification ends.
                predicate=lambda state: len(state.runs) >= 2
                and state.runs[-1].phase is RunPhase.SUCCEEDED
                and state.record.goal_outcome is None,
                what="Personal to end its turn on the workspace notification",
            )
            await converse(host, str(child_id), "Inspect the retained input again")
            await _personal_told(host, personal_id, runs=3)
            retained = await host.sdk.files.read_resource(
                SdkContextId(child_id), str(input_resource)
            )
            assert retained.unwrap().content == resource.unwrap().content

        async with open_lane_host(root) as recovered:
            await converse(recovered, str(child_id), "Inspect the restored input")
            state = await wait_for_context_state(
                host_server_state(recovered.app),
                context_id=child_id,
                predicate=lambda state: state.record.goal_outcome is not None,
                what="the restarted workspace to consume its input",
            )
            await _personal_told(recovered, personal_id, runs=4)
            assert state.steps[-1].terminal is not None
            assert state.steps[-1].terminal.error is None
            assert (
                state.record.goal_signature.inputs == child.record.goal_signature.inputs
            )
