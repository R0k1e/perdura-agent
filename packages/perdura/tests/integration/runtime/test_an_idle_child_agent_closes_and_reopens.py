"""Perdura closes an idle child Agent, and a new delegation reopens it.

A real Host runs a Workspace and its child on the CodeRun path; the model's
turns are scripted. The child completes the one task it was given and goes
idle, so Perdura closes it while its Workspace stays open. The next task its
parent delegates reopens it with the names its earlier code bound.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    configure_local_provider,
    execute_python_turn,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


_TASKS = {
    "keep-first": "await item.complete(result=(kept := 20))",
    "keep-second": "await item.complete(result=kept + 1)",
}


def _child_of(host: LaneHost, parent_id: str) -> str:
    directory = host_server_state(host.app).services.runtime.state.contexts
    (child,) = (
        entry.intent.context_id
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
    )
    return str(child)


def _settled(state: ContextState) -> bool:
    facts = inference_read_facts(state)
    return bool(facts) and facts[-1].phase is RunPhase.SUCCEEDED


def _returned(tasks: int):
    def returned(state: ContextState) -> bool:
        ended = [item for item in state.delegations if item.outcome is not None]
        return len(ended) == tasks

    return returned


def _closed_after(tasks: int):
    def closed(state: ContextState) -> bool:
        completed = [
            item for item in state.work.items if item.phase is WorkPhase.COMPLETED
        ]
        return (
            len(completed) == tasks
            and state.record.lifecycle is ContextLifecycle.CLOSED
        )

    return closed


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The loop variable holds one of two literal delegation programs.",
)
@pytest.mark.anyio
async def test_a_task_reopens_the_child_perdura_closed_with_its_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with DelegatedWorkInference("Ready.", tasks=_TASKS) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Keep numbers through a helper",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("number-keeper"),
            )
            assert isinstance(created, Success), created
            workspace_id = str(created.unwrap().context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace_id,
                predicate=_settled,
                what="the Workspace to finish opening",
            )
            hand_first = (
                "helper = await agents.create('Keep numbers')\n"
                "item = await helper.delegate('keep-' + 'first')\n"
                "print(await item)"
            )
            hand_second = (
                "item = await helper.delegate('keep-' + 'second')\nprint(await item)"
            )
            for tasks, (message, program) in enumerate(
                (("begin-keeping", hand_first), ("go-again", hand_second)), start=1
            ):
                # The joined task marker appears only in the child's requests.
                inference.answer_when(
                    message,
                    execute_python_turn("Hand the number to the helper.", program),
                )
                for _ in range(4):
                    inference.enqueue_response("Done.")
                await post_directed_message(host, workspace_id, message)
                workspace = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=workspace_id,
                    predicate=_returned(tasks),
                    what=f"task {tasks} to return to the Workspace",
                )
                child_id = _child_of(host, workspace_id)
                child = await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=child_id,
                    predicate=_closed_after(tasks),
                    what=f"Perdura to close the helper after task {tasks}",
                )
                assert workspace.record.lifecycle is ContextLifecycle.OPEN
            assert [
                None if item.returned is None else item.returned.value
                for item in child.work.items
            ] == [20, 21]
            # A Workspace persists while its idle child closes.
            workspace = host_server_state(host.app).services.runtime.resident_state(
                ContextId(workspace_id)
            )
            assert workspace.record.lifecycle is ContextLifecycle.OPEN
