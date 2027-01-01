"""Personal opens a workspace in a CodeRun and delegates its first task there.

A real Host runs both Agents on the CodeRun path; the model's turns are
scripted. Creation carries no work, but it starts the workspace's opening
inference, which may be asked before the delegated task arrives.
"""

from pathlib import Path

import pytest
from helpers.context_view import view_context
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import configure_local_provider, execute_python_turn
from perdura.abi.tool.availability import AgentRole
from perdura.primitive.identities import ContextId


@pytest.mark.anyio
async def test_personal_opens_a_workspace_and_takes_its_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = tmp_path / "instance"
    with DelegatedWorkInference(
        execute_python_turn(
            "Open the ledger and have the first entry summed.",
            "ledger = await workspace.open('Keep the ledger')\n"
            "item = await ledger.delegate('sum-' + 'the-entry')\n"
            "await item",
        ),
        # Plain replies, taken in request order: the workspace's opening
        # inference, its inference after the task, and Personal's.
        "Ready.",
        "The ledger holds 42.",
        "Nothing more.",
        tasks={"sum-the-entry": "await item.complete(result=42)"},
    ) as inference:
        await configure_local_provider(instance, inference.port, monkeypatch)
        async with open_lane_host(instance) as host:
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Start my ledger")
            personal = await wait_for_context_state(
                host_server_state(host.app),
                context_id=personal_id,
                predicate=lambda state: bool(state.code_run_ends),
                what="Personal's code to take the workspace's result",
            )
            (outcome,) = personal.code_run_ends
            assert outcome.value_excerpt == "42", outcome.detail
            runtime = host_server_state(host.app).services.runtime
            (opened,) = (
                entry.intent
                for entry in runtime.state.contexts.entries
                if entry.intent.parent_context_id == ContextId(personal_id)
            )
            assert opened.layer is AgentRole.WORKSPACE
            workspace = await view_context(runtime, opened.context_id)
            (task,) = workspace.work_items
            (end,) = workspace.ends_of(task.work_item_id)
            assert end.returned is not None
            assert end.returned.value == 42


__all__: list[str] = []
