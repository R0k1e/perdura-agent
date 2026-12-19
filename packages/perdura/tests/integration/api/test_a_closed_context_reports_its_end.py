"""A closed Context tells its observers that it ended.

A workspace whose Run returned keeps that Run's value when Perdura reclaims
it. A Context that someone else closed before its work ended reads as
closed: Personal, closing its workspace, reads the closed lifecycle back.
"""

from pathlib import Path

import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_store_outcome,
)
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.primitive.identities import ContextId
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.contract_family("runtime.context")


async def _create(host: LaneHost, key: str) -> ContextId:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Finish the task once",
            spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=[]),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    return ContextId(str(created.unwrap().context_id))


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider program only returns a literal JSON object; it launches no process and acquires no dependency.",
)
@pytest.mark.anyio
async def test_a_returned_workspace_keeps_its_value_once_perdura_reclaims_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "returned"
    async with scripted_inference(
        root,
        monkeypatch,
        (execute_python_turn("Answer.", 'return {"answer": 42}'),),
    ):
        async with open_lane_host(root) as host:
            context_id = await _create(host, "returned")
            outcome = await wait_for_store_outcome(host.store_root, context_id)
            assert outcome.status is RunOutcomeStatus.RETURNED, outcome.error
            assert outcome.output == {"answer": 42}, outcome
            closed = await wait_for_context_state(
                host_server_state(host.app),
                context_id=str(context_id),
                predicate=lambda state: state.record.lifecycle
                is ContextLifecycle.CLOSED,
                what="Perdura reclaimed the returned workspace",
            )
            # Reclaim needs a returned Run, so the closed workspace keeps it.
            reclaimed = run_outcome(closed)
            assert reclaimed.status is RunOutcomeStatus.RETURNED, reclaimed.error
            assert reclaimed.output == {"answer": 42}, reclaimed


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed provider programs open and close one workspace; none launches a process nor acquires dependencies.",
)
@pytest.mark.anyio
async def test_a_parent_that_closes_an_unfinished_child_reads_it_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Closing an Agent is Personal's management operation, so Personal is the
    # parent that opens the workspace and closes it before its work ended.
    root = tmp_path / "closed-child"
    async with scripted_inference(
        root,
        monkeypatch,
        (
            execute_python_turn(
                "Open a workspace and wait.",
                'helper = await workspace.open("Park until closed.")\nawait suspend()',
            ),
            execute_python_turn("Park.", "await suspend()"),
        ),
    ) as inference:
        async with open_lane_host(root) as host:
            personal_id = await personal_context_id(host)
            await post_directed_message(host, personal_id, "Open a helper.")
            server = host_server_state(host.app)
            await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                what="Personal to park after opening its workspace",
            )
            directory = server.services.runtime.state.contexts
            (helper_id,) = [
                str(entry.intent.context_id)
                for entry in directory.entries
                if entry.intent.parent_context_id == ContextId(personal_id)
            ]
            await wait_for_context_state(
                server,
                context_id=helper_id,
                predicate=lambda state: bool(state.runs)
                and state.runs[-1].phase is RunPhase.WAITING,
                what="the workspace to park",
            )
            inference.enqueue_response(
                execute_python_turn(
                    "Close the workspace and read it back.",
                    """closed = await helper.close()
assert closed["lifecycle"] in {"closing", "closed"}, closed
return""",
                )
            )
            await post_directed_message(host, personal_id, "Stop the helper.")
            settled = await wait_for_context_state(
                server,
                context_id=personal_id,
                predicate=lambda state: inference.unserved_turns == 0
                and state.runs[-1].phase
                in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED},
                what="Personal to finish closing its workspace",
            )
            assert settled.runs[-1].phase is RunPhase.SUCCEEDED, settled.runs[-1]
            assert settled.runs[-1].error is None, settled.runs[-1]
            await wait_for_context_state(
                server,
                context_id=helper_id,
                predicate=lambda state: state.record.lifecycle
                is ContextLifecycle.CLOSED,
                what="the closed workspace to read closed",
            )
