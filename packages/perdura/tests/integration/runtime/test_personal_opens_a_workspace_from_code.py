"""Personal opens a workspace in a CodeRun and delegates its first task there.

A real Host runs both Agents on the CodeRun path; the model's turns are
scripted. Creation starts no work: the workspace first acts on the delegated
task. A folder needs the person's approval, which code cannot ask for, so the
call that names one opens nothing.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import configure_local_provider, execute_python_turn
from perdura.abi.tool.availability import AgentRole
from perdura.primitive.identities import ContextId

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Only the repr-quoted path of the test's own folder is inserted into the fixed program.",
)
@pytest.mark.anyio
async def test_personal_opens_a_workspace_and_takes_its_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    project = tmp_path / "project"
    project.mkdir()
    instance = tmp_path / "instance"
    with DelegatedWorkInference(
        execute_python_turn(
            "Open the ledger and have the first entry summed.",
            "from perdura.abi.execution.syscall import OperationFailed\n"
            "try:\n"
            f"    await workspace.open('Nowhere', folder={str(project)!r})\n"
            "except OperationFailed:\n"
            "    refused = True\n"
            "ledger = await workspace.open('Keep the ledger')\n"
            "item = await ledger.delegate('sum-' + 'the-entry')\n"
            "(refused, await item)",
        ),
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
                predicate=lambda state: bool(state.code_runs.settled),
                what="Personal's code to take the workspace's result",
            )
            (outcome,) = personal.code_runs.settled
            assert outcome.value_excerpt == "(True, 42)", outcome.detail
            runtime = host_server_state(host.app).services.runtime
            (opened,) = (
                entry.intent
                for entry in runtime.state.contexts.entries
                if entry.intent.parent_context_id == ContextId(personal_id)
            )
            assert opened.layer is AgentRole.WORKSPACE
            (task,) = runtime.resident_state(opened.context_id).work.items
            assert task.returned is not None
            assert task.returned.value == 42


__all__: list[str] = []
