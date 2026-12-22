"""A workspace wakes for directed messages, and records only changed files."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.conversation_runs import (
    permitted_workspace_context,
    post_directed_message,
)
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.contracts.dashboard.code_runs import DashboardCodeRunFilesView
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.state import ContextState

pytestmark = pytest.mark.contract_family("runtime.context")

_WRITE = """from pathlib import Path
(Path(me.workspace) / "note.txt").write_text("one line\\n", encoding="utf-8")"""


async def _files(
    host: LaneHost, workspace: str, code_run_id: str
) -> DashboardCodeRunFilesView:
    response = await host.http.get(
        f"/ui-api/v1/contexts/{workspace}/code-runs/{code_run_id}/files"
    )
    assert response.status_code == 200, response.text
    return DashboardCodeRunFilesView.model_validate(response.json())


def _answered(state: ContextState, message_id: str, notes: int) -> bool:
    return (
        len(state.code_runs.notes) == notes
        and str(state.code_runs.notes[-1].input_message_id) == message_id
    )


@pytest.mark.anyio
async def test_a_workspace_agent_is_woken_by_messages_not_by_its_own_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "own-writes"
    turns = (
        code_tool_turn("Writing the note.", _WRITE),
        "The note is written.",
        code_tool_turn("Writing the same note.", _WRITE),
        "The same note is written.",
        "Waiting for the next message.",
    )
    async with scripted_inference(root, monkeypatch, turns) as inference:
        async with open_lane_host(root) as host:
            workspace = await permitted_workspace_context(host)
            server = host_server_state(host.app)

            message = await post_directed_message(host, workspace, "Write the note.")
            first = await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda state: _answered(state, message, 1),
                what="the writing inference to conclude",
            )
            (first_run,) = first.code_runs.settled
            assert first_run.outcome is CodeRunOutcome.SUCCEEDED, first_run.traceback
            first_files = await _files(
                host, workspace, str(first_run.claim.code_run_id)
            )
            (first_change,) = first_files.changes
            assert Path(first_change.path).name == "note.txt"
            assert first_change.diff is not None
            assert first_change.diff.old_text is None
            assert first_change.diff.new_text == "one line\n"
            assert inference.request_count == 2

            message = await post_directed_message(host, workspace, "Write it again.")
            second = await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda state: _answered(state, message, 2),
                what="the second directed message's inference to conclude",
            )
            first_again, second_run = second.code_runs.settled
            assert first_again == first_run
            assert second_run.outcome is CodeRunOutcome.SUCCEEDED, second_run.traceback
            second_files = await _files(
                host, workspace, str(second_run.claim.code_run_id)
            )
            # CodeRun files keep write attempts even when the content does not
            # change. The second write has the same before and after text.
            (second_change,) = second_files.changes
            assert second_change.path == first_change.path
            assert second_change.diff is not None
            assert second_change.diff.old_text == first_change.diff.new_text
            assert second_change.diff.new_text == first_change.diff.new_text
            assert inference.request_count == 4

            message = await post_directed_message(host, workspace, "Anything else?")
            third = await wait_for_context_state(
                server,
                context_id=workspace,
                predicate=lambda state: _answered(state, message, 3),
                what="the third directed message's inference to conclude",
            )
            assert third.code_runs.settled == second.code_runs.settled
            assert inference.request_count == 5
        assert inference.exhausted_requests == 0
