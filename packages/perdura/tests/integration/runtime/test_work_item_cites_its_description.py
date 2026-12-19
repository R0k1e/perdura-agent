"""A WorkItem cites its Context instructions through the opening Message.

The reference grounds creation, renders the instructions' coordinate and excerpt, and
resolves to the same Context Handle from the creating and later Steps.
"""

from __future__ import annotations

import pytest
from helpers.context_completion import (
    RunOutcomeStatus,
    run_outcome,
    wait_for_context_completion,
)
from helpers.grounded_work_prelude import OBSERVE_INPUT_PROGRAM
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost
from helpers.queued_inference import (
    QueuedInferenceServer,
    execute_python_turn,
    written_report_return,
)
from helpers.tool_sandbox_lane_support import (
    read_written_json_object,
)
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from perdura.sdk import ContextId as SdkContextId
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

_TASK_TEXT = "Extract the title of every PDF in the inbox folder."

_CITE_THE_DESCRIPTION = execute_python_turn(
    "Creating the WorkItem this Context's instructions call for.",
    """observation = me.mailbox[0][0]
cited_description = await work.create(
    "extract the titles", refs=[me.context], done_when=["the titles are extracted"]
)
cited = await work.create(
    "extract the titles",
    refs=[me.context, observation],
    done_when=["the titles are extracted"],
)
report = {
    "description_only_refs_are_the_items": [cited_description.refs[0] is me.context],
    "displays": list(cited.ref_displays),
    "step": me.step,
    "description": me.instructions,
    "refs_are_the_items": [cited.refs[0] is me.context, cited.refs[1] is observation],
}""",
)

_READ_REFS_LATER = execute_python_turn(
    "Reading what the WorkItem cites from a later Step.",
    """report["later_refs_are_the_items"] = [
    cited.refs[0] is me.context,
    cited.refs[1] is me.mailbox[0][0],
]
report["later_description"] = cited.refs[0].instructions
report["later_description_only_is_the_item"] = cited_description.refs[0] is me.context
await cited.cancel()
await cited_description.cancel()
"""
    + written_report_return(),
)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_work_item_cites_its_tasks_description(
    host: LaneHost,
    lane_inference: QueuedInferenceServer,
) -> None:
    lane_inference.load(
        (
            OBSERVE_INPUT_PROGRAM,
            _CITE_THE_DESCRIPTION,
            _READ_REFS_LATER,
        )
    )
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions=_TASK_TEXT,
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:work-item-cites-description"),
    )
    assert isinstance(created, Success), created
    result = await wait_for_context_completion(
        host.sdk, SdkContextId(created.unwrap().context_id)
    )

    assert isinstance(result, Success), result

    run = result.unwrap()

    assert run.status is RunOutcomeStatus.RETURNED, run.error

    output = await host.read(
        read_written_json_object, run.context_id, context="work-item cites description"
    )

    assert output["description_only_refs_are_the_items"] == [True]

    assert output["later_description_only_is_the_item"] is True

    description = output["description"]

    assert isinstance(description, str) and description

    displays = output["displays"]
    assert isinstance(displays, list) and len(displays) == 2
    description_display, observation_display = displays
    assert isinstance(description_display, str)
    assert isinstance(observation_display, str)

    assert "me.context" in description_display
    assert "me.mailbox[0][0]" in observation_display

    assert output["refs_are_the_items"] == [True, True]

    assert output["later_refs_are_the_items"] == [True, True]

    assert output["later_description"] == description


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
                """ref = me.context
refused = []
for invalid in (["first result", "second result"], ["first", "second", "third"]):
    try:
        await work.create("Rejected work", refs=[ref], done_when=invalid)
    except ValueError:
        refused.append(True)
    else:
        refused.append(False)
string_item = await work.create("String claim", refs=[ref], done_when="the report exists")
list_item = await work.create("List claim", refs=[ref], done_when=["the report exists"])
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
            ),
            execute_python_turn("Return the declaration results.", "return report"),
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
    assert len(state.work.items) == 2
    assert {item.goal for item in state.work.items} == {"String claim", "List claim"}
    assert {item.done_when for item in state.work.items} == {("the report exists",)}
    list_record = next(item for item in state.work.items if item.goal == "List claim")
    assert len(list_record.refs) == 1
    assert list_record.refs[0].message_id == state.record.opened_message_id


pytestmark = pytest.mark.contract_family("runtime.work")
