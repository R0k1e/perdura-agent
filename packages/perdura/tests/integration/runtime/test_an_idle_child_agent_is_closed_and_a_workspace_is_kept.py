"""Perdura closes an idle child Agent unless it holds an open WorkItem.

A real Host runs a Workspace and two children on the CodeRun path; the model's
turns are scripted. One child completes the task it was given and goes idle,
so Perdura closes it at the log advance that settled it. The other leaves its
task open: it stays open while idle, and again after the Host starts over.
The Workspace is never closed.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import read_test_context_state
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

pytestmark = pytest.mark.contract_family("runtime.context")

_FINISHER = "Finish one task"
_HOLDER = "Hold one task"

# Each marker reaches only its receiver's requests: the delegating code joins
# it from two literals.
_TASKS = {
    "finish-me": "await item.complete(result=1)",
    "hold-me": "kept_open = item",
}

_DELEGATE = execute_python_turn(
    "Hand one task to each helper.",
    f"""finisher = await agents.create({_FINISHER!r})
holder = await agents.create({_HOLDER!r})
finished = await finisher.delegate('finish-' + 'me')
holding = await holder.delegate('hold-' + 'me')
print(await finished)""",
)


def _child(host: LaneHost, parent_id: str, instructions: str) -> str:
    directory = host_server_state(host.app).services.runtime.state.contexts
    (child,) = (
        entry.intent.context_id
        for entry in directory.entries
        if entry.intent.parent_context_id == ContextId(parent_id)
        and entry.intent.instructions == instructions
    )
    return str(child)


def _settled(state: ContextState) -> bool:
    facts = inference_read_facts(state)
    return bool(facts) and facts[-1].phase is RunPhase.SUCCEEDED


def _quiet(state: ContextState) -> bool:
    facts = inference_read_facts(state)
    return (
        bool(facts)
        and all(fact.settled_at is not None for fact in facts)
        and state.code_runs.active_inference() is None
        and not state.code_runs.pending
    )


def _closed_with_its_task_done(state: ContextState) -> bool:
    return state.record.lifecycle is ContextLifecycle.CLOSED and any(
        item.phase is WorkPhase.COMPLETED for item in state.work.items
    )


def _idle_with_its_task_open(state: ContextState) -> bool:
    return bool(state.work.open_items(state.record.context_id)) and _quiet(state)


@pytest.mark.anyio
async def test_only_an_idle_child_without_open_work_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with DelegatedWorkInference("Ready.", tasks=_TASKS) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Share tasks between two helpers",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("two-helpers"),
            )
            assert isinstance(created, Success), created
            workspace_id = str(created.unwrap().context_id)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace_id,
                predicate=_settled,
                what="the Workspace to finish opening",
            )
            inference.answer_when("share-tasks", _DELEGATE)
            for _ in range(8):
                inference.enqueue_response("Done.")
            await post_directed_message(host, workspace_id, "share-tasks")
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=workspace_id,
                predicate=lambda state: any(
                    item.outcome is not None for item in state.delegations
                ),
                what="the finished task to return to the Workspace",
            )
            finisher_id = _child(host, workspace_id, _FINISHER)
            holder_id = _child(host, workspace_id, _HOLDER)
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=finisher_id,
                predicate=_closed_with_its_task_done,
                what="Perdura to close the helper that finished its task",
            )
            holder = await wait_for_context_state(
                host_server_state(host.app),
                context_id=holder_id,
                predicate=_idle_with_its_task_open,
                what="the helper holding an open task to go idle",
            )
            assert holder.record.lifecycle is ContextLifecycle.OPEN
            workspace = host_server_state(host.app).services.runtime.resident_state(
                ContextId(workspace_id)
            )
            assert workspace.record.lifecycle is ContextLifecycle.OPEN

        # Host start evaluates the same rule over the same settled facts.
        async with open_lane_host(tmp_path) as host:
            holder = await host.read(read_test_context_state, ContextId(holder_id))
            assert holder.record.lifecycle is ContextLifecycle.OPEN
            assert holder.work.open_items(holder.record.context_id)
            finisher = await host.read(read_test_context_state, ContextId(finisher_id))
            assert finisher.record.lifecycle is ContextLifecycle.CLOSED
            workspace = await host.read(
                read_test_context_state, ContextId(workspace_id)
            )
            assert workspace.record.lifecycle is ContextLifecycle.OPEN
