"""A WorkItem cites its Context instructions through the opening Message.

The reference grounds creation, renders the instructions' coordinate and excerpt, and
resolves to the same Context Handle from the creating and later Steps.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_context_completion,
)
from helpers.conversation_runs import post_directed_message
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    NATIVE_REPORT_RETURN_MARKER,
    ExecutePythonTurn,
    QueuedInferenceServer,
    code_tool_turn,
    configure_local_provider,
    execute_python_turn,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_TASK_TEXT = "Extract the title of every PDF in the inbox folder."


@pytest.mark.asyncio(loop_scope="session")
async def test_completion_reports_only_the_open_wait_it_ends(
    host: LaneHost, lane_inference: QueuedInferenceServer
) -> None:
    lane_inference.load(
        (
            code_tool_turn(
                "Finish the item.",
                """pending = await work.create("Pending", refs=[], done_when="ready")
item = await work.create("Finish", refs=[], done_when="done")
await item.update(waiting_for=pending)
completed = await item.complete()
assert completed["phase"] == "completed", completed
assert completed["still_open"] == {"kind": "work_item", "target_id": pending.work_item_id}, completed
assert "still_open" not in await item.state()
await item.reopen()
await item.update(waiting_for=pending)
await pending.complete()
assert "still_open" not in await item.complete()""",
            ),
            "Done.",
        )
    )
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Finish with an open dependency",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("open-dependency"),
    )
    result = await wait_for_context_completion(
        host.sdk, SdkContextId(created.unwrap().context_id)
    )
    (end,) = result.unwrap().state.code_run_ends
    assert end.outcome is CodeRunOutcome.SUCCEEDED, end.traceback


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The interpolated values are invalid Work declaration shapes and scenario-owned Context refs in a fixed API-refusal program.",
)
@pytest.mark.asyncio(loop_scope="session")
async def test_work_declarations_refuse_invalid_shapes_without_changing_state(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load(
        (
            execute_python_turn(
                "Exercise the public Work declaration boundaries.",
                """refused = []
for invalid in (["first result", "second result"], ["first", "second", "third"]):
    try:
        await work.create("Rejected work", refs=[opening_request], done_when=invalid)
    except ValueError:
        refused.append(True)
    else:
        refused.append(False)
string_item = await work.create("String claim", refs=[opening_request], done_when="the report exists")
list_item = await work.create("List claim", refs=[opening_request], done_when=["the report exists"])
for invalid in (["first result", "second result"], ["first", "second", "third"]):
    try:
        await string_item.update(goal="Rejected revision", done_when=invalid)
    except ValueError:
        refused.append(True)
    else:
        refused.append(False)
await string_item.update(done_when="the report exists")
await list_item.update(done_when=["the report exists"])
report = {"refused": refused}
report["string_claim"] = list(string_item.done_when)
report["list_claim"] = list(list_item.done_when)
report["string_goal"] = string_item.goal
await string_item.cancel()
await list_item.cancel()
""",
                opening_reference=True,
            ),
            execute_python_turn(
                "Return the declaration results.",
                f"report  # {NATIVE_REPORT_RETURN_MARKER}",
            ),
        )
    )
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Inspect Work declaration contracts",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:work-declaration-shapes"),
    )
    assert isinstance(created, Success), created
    context_id = created.unwrap().context_id
    result = await wait_for_context_completion(host.sdk, SdkContextId(context_id))
    assert isinstance(result, Success), result
    run = result.unwrap()
    assert run.status is RunOutcomeStatus.RETURNED, run.error
    failed = [
        item.traceback or item.detail
        for item in run.state.code_run_ends
        if item.outcome is not CodeRunOutcome.SUCCEEDED
    ]
    assert not failed, failed
    assert run.output == {
        "refused": [True] * 4,
        "string_claim": ["the report exists"],
        "list_claim": ["the report exists"],
        "string_goal": "String claim",
    }
    state = await host.on_loop(
        wait_for_context_state,
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda snapshot: run_outcome(snapshot).status
        is not RunOutcomeStatus.PENDING,
        what="the completed Work declaration test",
    )
    assert len(state.work_items) == 2
    assert {item.goal for item in state.work_items} == {"String claim", "List claim"}
    assert {item.done_when for item in state.work_items} == {("the report exists",)}
    list_record = next(item for item in state.work_items if item.goal == "List claim")
    assert len(list_record.refs) == 1
    # The citation is the opening input the first inference read.
    opening = state.inferences[0].origin.input_message_id
    assert state.opened_with(opening)
    assert list_record.refs[0].message_id == opening


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Quote only the actual Context opening Message id into this fixed Work citation program.",
)
def _native_citation_program(opening_id: str) -> ExecutePythonTurn:
    return code_tool_turn(
        "Cite the Context's actual description and the operator's additional input.",
        f"""opening_id = {opening_id!r}
instruction = next(
    row for row in (await me.dashboard.messages())["messages"]
    if row["data"].get("text") == "Please inspect the titles."
)
input_id = instruction["message_id"]
description_only = await work.create(
    "Extract the titles from the instructions",
    refs=[opening_id],
    done_when="The titles are extracted.",
)
cited = await work.create(
    "Extract the verified titles",
    refs=[opening_id, input_id],
    done_when="The titles are extracted.",
)
assert [ref.message_id for ref in description_only.refs] == [opening_id]
assert [ref.message_id for ref in cited.refs] == [opening_id, input_id]""",
    )


@pytest.mark.anyio
async def test_native_work_cites_its_opening_and_operator_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with GoalRoutedInferenceServer(("Ready for the title task.",)) as inference:
        await configure_local_provider(tmp_path, inference.port, monkeypatch)
        async with open_lane_host(tmp_path) as host:
            server = host_server_state(host.app)
            created = await host.http.post(
                "/api/v1/contexts",
                json={
                    "instructions": _TASK_TEXT,
                    "spec": {"model_id": "fake-model", "mcp_servers": []},
                },
                headers=headers("native-work-cites", "native-work-cites"),
            )
            assert created.status_code == 200, created.text
            context_id = str(created.json()["context_id"])
            opening = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: bool(state.inference_facts)
                and state.inference_facts[-1].phase is RunPhase.SUCCEEDED,
                what="the Context opening observation to settle",
            )
            assert opening.record.opened_message_id is not None
            opening_id = str(opening.record.opened_message_id)
            inference.enqueue_response(_native_citation_program(opening_id))
            inference.enqueue_response(
                code_tool_turn(
                    "Read the retained Work citations in a later CodeRun.",
                    """assert me.instructions == "Extract the title of every PDF in the inbox folder."
assert [ref.message_id for ref in cited.refs] == [opening_id, input_id]
assert [ref.message_id for ref in description_only.refs] == [opening_id]
await cited.cancel()
await description_only.cancel()""",
                )
            )
            inference.enqueue_response("The cited WorkItems are recorded.")
            input_id = await post_directed_message(
                host, context_id, "Please inspect the titles."
            )
            settled = await wait_for_context_state(
                server,
                context_id=context_id,
                predicate=lambda state: len(state.inference_facts) == 2
                and state.inference_facts[-1].phase is RunPhase.SUCCEEDED,
                what="the two native citation CodeRuns to finish",
            )
            assert len(settled.code_run_ends) == 2
            for code in settled.code_run_ends:
                assert code.outcome is CodeRunOutcome.SUCCEEDED, (
                    code.traceback or code.detail
                )
            assert len(settled.work_items) == 2
            assert {
                item.goal: [str(ref.message_id) for ref in item.refs]
                for item in settled.work_items
            } == {
                "Extract the titles from the instructions": [opening_id],
                "Extract the verified titles": [opening_id, input_id],
            }
            assert inference.request_count == 4
            assert inference.exhausted_requests == 0
