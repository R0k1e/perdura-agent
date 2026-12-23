"""A closed Context retains its results and tells its observers that it ended."""

from pathlib import Path

import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_store_outcome,
)
from helpers.conversation_runs import permitted_workspace_context, post_directed_message
from helpers.delegated_work import DelegatedWorkInference
from helpers.host_context_observation import (
    latest_inference_phase,
    wait_for_context_state,
)
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    code_tool_turn,
    configure_local_provider,
    scripted_inference,
)
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.context.work.records import WorkPhase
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
async def test_a_finished_workspace_keeps_its_value_when_the_operator_archives_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "returned"
    async with scripted_inference(
        root,
        monkeypatch,
        (code_tool_turn("Answer.", '{"answer": 42}'), "Answered."),
    ):
        async with open_lane_host(root) as host:
            context_id = await _create(host, "returned")
            outcome = await wait_for_store_outcome(host.store_root, context_id)
            assert outcome.status is RunOutcomeStatus.RETURNED, outcome.error
            assert outcome.output == {"answer": 42}, outcome
            finished = await host_server_state(host.app).services.runtime.current(
                context_id
            )
            assert finished.record.lifecycle is ContextLifecycle.OPEN
            archived = await host.http.post(
                f"/ui-api/v1/workspaces/{context_id}:archive",
                params={"wait_for_archived": "true"},
                json={"expected_revision": finished.record.revision},
                headers=headers("archive-workspace", "archive-workspace"),
            )
            assert archived.status_code == 200, archived.text
            lifecycle = await host.http.get(
                f"/ui-api/v1/workspaces/{context_id}/lifecycle"
            )
            assert lifecycle.status_code == 200, lifecycle.text
            assert lifecycle.json()["lifecycle"] == ContextLifecycle.CLOSED.value
            closed = await host_server_state(host.app).services.runtime.current(
                context_id
            )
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
    # The Workspace creates a child Agent and closes it while its work is active.
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    root = tmp_path / "closed-child"
    with DelegatedWorkInference(
        *("Waiting for another request.",) * 6,
        tasks={"unfinished-work": "item"},
    ) as inference:
        await configure_local_provider(root, inference.port, monkeypatch)
        inference.answer_when(
            "Open a helper.",
            code_tool_turn(
                "Open a child and delegate work.",
                "helper = await agents.create('Keep the review open.')\n"
                "pending = await helper.delegate('unfinished-' + 'work')",
            ),
        )
        async with open_lane_host(root) as host:
            parent_id = await permitted_workspace_context(host)
            await post_directed_message(host, parent_id, "Open a helper.")
            server = host_server_state(host.app)
            opened = await wait_for_context_state(
                server,
                context_id=parent_id,
                predicate=lambda state: bool(state.code_runs.settled)
                and latest_inference_phase(state)
                in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED},
                what="the Workspace to finish opening its child",
            )
            assert latest_inference_phase(opened) is RunPhase.SUCCEEDED
            (opening_code,) = opened.code_runs.settled
            assert opening_code.outcome is CodeRunOutcome.SUCCEEDED, (
                opening_code.traceback
            )
            directory = server.services.runtime.state.contexts
            (helper_id,) = [
                str(entry.intent.context_id)
                for entry in directory.entries
                if entry.intent.parent_context_id == ContextId(parent_id)
            ]
            working = await wait_for_context_state(
                server,
                context_id=helper_id,
                predicate=lambda state: bool(state.code_runs.settled)
                and latest_inference_phase(state)
                in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED}
                and not state.code_runs.pending,
                what="the helper to finish its inference",
            )
            assert latest_inference_phase(working) is RunPhase.SUCCEEDED
            (work_code,) = working.code_runs.settled
            assert work_code.outcome is CodeRunOutcome.SUCCEEDED, work_code.traceback
            assert [item.phase for item in working.work.items] == [WorkPhase.ACTIVE]
            inference.answer_when(
                "Stop the helper.",
                code_tool_turn(
                    "Close the workspace and read it back.",
                    """closed = await helper.close()
assert closed["lifecycle"] in {"closing", "closed"}, closed
True""",
                ),
            )
            await post_directed_message(host, parent_id, "Stop the helper.")
            settled = await wait_for_context_state(
                server,
                context_id=parent_id,
                predicate=lambda state: len(state.code_runs.settled) >= 2
                and latest_inference_phase(state)
                in {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED},
                what="the Workspace to finish closing its child",
            )
            (last,) = inference_read_facts(settled)[-1:]
            assert last.phase is RunPhase.SUCCEEDED, last
            assert last.error is None, last
            close_code = settled.code_runs.settled[-1]
            assert close_code.outcome is CodeRunOutcome.SUCCEEDED, close_code.traceback
            closed = await wait_for_context_state(
                server,
                context_id=helper_id,
                predicate=lambda state: state.record.lifecycle
                is ContextLifecycle.CLOSED,
                what="the closed workspace to read closed",
            )

            # Closing keeps state: the unfinished WorkItem stays for a reopen.
            assert [item.phase for item in closed.work.items] == [WorkPhase.ACTIVE]
