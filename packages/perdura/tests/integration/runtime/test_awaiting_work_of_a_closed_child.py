"""Code awaits a WorkItem whose worker Perdura already closed.

A child completes the task it was delegated and goes idle, so Perdura closes
it. Code of its parent that awaits the WorkItem afterwards gets the recorded
result.
"""

from pathlib import Path

import pytest
from helpers.conversation_runs import post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    configure_local_provider,
    execute_python_turn,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


def _settled(state: ContextState) -> bool:
    facts = inference_read_facts(state)
    return bool(facts) and facts[-1].phase is RunPhase.SUCCEEDED


def _closed_with_its_work_done(state: ContextState) -> bool:
    return state.record.lifecycle is ContextLifecycle.CLOSED and any(
        item.phase is WorkPhase.COMPLETED for item in state.work.items
    )


async def test_code_awaits_work_its_closed_child_completed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    tasks = {"keep-number": "await item.complete(result=20)"}
    with DelegatedWorkInference("Ready.", tasks=tasks) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Keep a number through a helper",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
                ),
                idempotency_key=IdempotencyKey("closed-worker"),
            )
            assert isinstance(created, Success), created
            workspace_id = str(created.unwrap().context_id)
            await wait_for_context_state(
                server,
                context_id=workspace_id,
                predicate=_settled,
                what="the Workspace to finish opening",
            )
            inference.answer_when(
                "begin-keeping",
                execute_python_turn(
                    "Hand the number to the helper.",
                    "helper = await agents.create('Keep numbers')\n"
                    "item = await helper.delegate('keep-' + 'number')",
                ),
            )
            inference.answer_when(
                "read-the-number",
                execute_python_turn(
                    "Read the helper's number.", "print('kept', await item)"
                ),
            )
            for _ in range(6):
                inference.enqueue_response("Done.")
            await post_directed_message(host, workspace_id, "begin-keeping")
            await wait_for_context_state(
                server,
                context_id=workspace_id,
                predicate=lambda state: any(
                    item.outcome is not None for item in state.delegations
                ),
                what="the task to return to the Workspace",
            )
            (helper_id,) = (
                server.services.runtime.state.contexts.descendant_context_ids(
                    ContextId(workspace_id)
                )
            )
            await wait_for_context_state(
                server,
                context_id=str(helper_id),
                predicate=_closed_with_its_work_done,
                what="Perdura to close the helper",
            )
            await post_directed_message(host, workspace_id, "read-the-number")
            workspace = await wait_for_context_state(
                server,
                context_id=workspace_id,
                predicate=lambda state: len(state.code_runs.settled) == 2,
                what="the Workspace to read the closed helper's number",
            )
            reading = workspace.code_runs.settled[-1]
            assert reading.outcome is CodeRunOutcome.SUCCEEDED, reading.traceback
            assert "kept" in reading.stdout_tail, reading.stdout_tail
