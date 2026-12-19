"""Perdura closes an idle child Agent, and a new delegation reopens it.

A real Host runs a Workspace and its child on the CodeRun path; the model's
turns are scripted. The child completes the one task it was given and goes
idle, so Perdura closes it while its Workspace stays open. The next task its
parent delegates reopens it with the names its earlier code bound. The child is
created on the Step runtime, which is where `agents.create` is bound today.
"""

import json
import re
from pathlib import Path

import pytest
from helpers.conversation_runs import post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    ProviderRequest,
    QueuedInferenceServer,
    ScriptedTurn,
    configure_local_provider,
    execute_python_turn,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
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


class _KeeperInference(QueuedInferenceServer):
    """Answers the child's two tasks with the WorkItem id its request states."""

    def __init__(self) -> None:
        super().__init__(
            (
                execute_python_turn(
                    "Create a helper.",
                    "await agents.create('helper-' + 'opening')\nreturn",
                ),
            )
        )
        # The marker of each task, and what the child's code returns for it.
        self._tasks = {"keep-first": "kept := 20", "keep-second": "kept + 1"}
        self._completed: set[str] = set()

    @local_launch_effect(
        LaunchEffect.DATA_ONLY,
        reason="Only a repr-quoted WorkItem id and one of two fixed expressions are inserted into the fixed completion program.",
    )
    def _answer_outside_the_script(
        self, request: ProviderRequest
    ) -> ScriptedTurn | None:
        text = json.dumps(request.payload)
        for marker, value in tuple(self._tasks.items()):
            if marker in text:
                del self._tasks[marker]
                (item,) = set(re.findall(r"w_[0-9a-z]{12}", text)) - self._completed
                self._completed.add(item)
                return execute_python_turn(
                    "Finish the task.",
                    f"await me.get({item!r}).complete(result=({value}))",
                )
        return super()._answer_outside_the_script(request)


def _child_of(host: LaneHost, parent_id: str) -> str:
    directory = host_server_state(host.app).services.runtime.state.contexts
    (child,) = (
        entry.intent.context_id
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
    )
    return str(child)


def _settled(state: ContextState) -> bool:
    return bool(state.runs) and state.runs[-1].phase is RunPhase.SUCCEEDED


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
    reason="Only the repr-quoted id of the already created child is inserted into the fixed delegation programs.",
)
@pytest.mark.anyio
async def test_a_task_reopens_the_child_perdura_closed_with_its_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _KeeperInference() as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        # The Step runtime creates the child; the CodeRun runtime takes it over.
        inference.answer_when(
            "helper-opening", execute_python_turn("Nothing to do yet.", "return")
        )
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
                what="the Workspace to create its helper",
            )
            child_id = _child_of(host, workspace_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=child_id,
                predicate=_settled,
                what="the helper's opening execution",
            )

        monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
        async with open_lane_host(tmp_path) as host:
            for tasks, (message, task) in enumerate(
                (("begin-keeping", "first"), ("go-again", "second")), start=1
            ):
                # The joined task marker appears only in the child's requests.
                inference.answer_when(
                    message,
                    execute_python_turn(
                        "Hand the number to the helper.",
                        f"item = await me.get({child_id!r}).delegate('keep-' + {task!r})\n"
                        "print(await item)",
                    ),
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
