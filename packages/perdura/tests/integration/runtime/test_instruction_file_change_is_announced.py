"""A change to declared resident content reaches the Run that was given it.

`resolve_data_plane_content` already re-reads every declared path at each Step
assembly, so what an Agent is given is current. What was missing is that the
change itself was never stated: an Agent read different instructions at its
next Step without being told they had changed.

The watch is an ordinary subscription the host registers per Context root over the
roots the registered declarations name, so this exercises the same
registration, watch, filter and delivery path an Agent's own file subscription
takes -- there is no second mechanism to test.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.context_completion import RunOutcomeStatus, wait_for_context_completion
from helpers.conversation_runs import converse, personal_context_id
from helpers.grounded_work_prelude import grounded_programs
from helpers.http_app import open_test_http_client, read_test_contextdir_file
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.tool_sandbox_lane_support import json_object
from perdura.sdk import (
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from pydantic import TypeAdapter
from returns.result import Success

# The Step that writes registers a wait on the WorkItem the prelude opened --
# for the next fire of either default watch -- and parks with `suspend()`: a
# Step that simply ends continues its Run into the next Step at once, which
# would read the count before the announcement lands. The wait's deadline is
# only a backstop: a watch that never delivers still wakes the Run, and the
# next Step reports `fires == 0` instead of leaving the Run parked.
_EDIT_OWN_INSTRUCTIONS = execute_python_turn(
    "Executing the requested step.",
    """import json
from pathlib import Path


def _instruction_rows(rows):
    return [row for row in rows if "AGENTS.md" in row["source"]["paths"]]


rows = await events.list_subscriptions()
declared = _instruction_rows(rows)
roots = sorted(row["source"]["root"] for row in declared)

# Nobody registered these: the host declares this content for every Run, so
# the watches over it are already here.
Path(me.workspace, "AGENTS.md").write_text("Prefer the shortest path.\\n", encoding="utf-8")

announced = " || ".join(
    "message.gist.subscription_id == " + json.dumps(row["subscription_id"])
    for row in declared
)
await scenario_work.wait(
    cel_condition='message.meta.name == "event.fired" && (' + announced + ")",
    timeout=__OBSERVATION_SECONDS__,
)
await suspend()""",
).replace("__OBSERVATION_SECONDS__", repr(RUNTIME_OBSERVATION_BUDGET_SECONDS))

# The Step the announcement (or the wait's deadline) woke reads the count. The
# commitment the prelude opened is closed here: the write was grounded on the
# projection frozen when the previous Step began, and a returning Run cannot
# finish with a non-terminal WorkItem.
_READ_THE_ANNOUNCEMENT = execute_python_turn(
    "Closing the watch after the announcement.",
    """await scenario_work.cancel()
rows = await events.list_subscriptions()
watch_ids = {row["subscription_id"] for row in declared}
counts = [row["fire_count"] for row in rows if row["subscription_id"] in watch_ids]
report = {"roots": roots, "fire_counts": counts}
Path(me.agentdir, "instruction-watch.json").write_text(json.dumps(report), encoding="utf-8")
return True""",
)


async def _run(client: Client) -> object:
    created = await client.contexts.create(
        ContextCreateRequest(
            instructions="edit the instructions this Run was given",
            spec=ContextCreateSpec(
                model_id="fake-model",
                mcp_servers=(),
            ),
        ),
        idempotency_key=IdempotencyKey("run:instruction-file-change"),
    )
    assert isinstance(created, Success), created
    result = await wait_for_context_completion(
        client, ContextId(created.unwrap().context_id)
    )
    assert isinstance(result, Success), result
    return result.unwrap()


@pytest.mark.anyio
async def test_a_run_is_given_watches_over_its_declared_resident_content(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The declarations decide what is watched, and a change to one announces."""

    store_root = tmp_path / "instance"
    # The scenario's own Step writes into the Run workdir, which requires a
    # WorkItem active as of that Step's start, so it runs behind the shared
    # grounding prelude rather than restating one here.
    async with scripted_inference(
        store_root,
        monkeypatch,
        grounded_programs(_EDIT_OWN_INSTRUCTIONS, _READ_THE_ANNOUNCEMENT),
    ):
        async with open_test_http_client(store_root) as client:
            run = await _run(client)
            assert run.status is RunOutcomeStatus.RETURNED, run.error
            report_bytes = await read_test_contextdir_file(
                store_root, ContextId(run.context_id), "instruction-watch.json"
            )

    report = json_object(json.loads(report_bytes), context="instruction change report")
    # One watch per declared root, named in the same vocabulary the declaration
    # uses -- the host declares AGENTS.md under both, so both are here without
    # the watch layer naming either.
    assert report["roots"] == [
        "context_shared",
        "run_workdir",
    ]
    fire_counts = TypeAdapter(list[int]).validate_python(report["fire_counts"])
    assert len(fire_counts) == 2
    assert sum(fire_counts) >= 1


pytestmark = pytest.mark.contract_family("runtime.files")


@pytest.mark.anyio
async def test_successive_executions_reuse_the_context_instruction_subscriptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    turns = tuple(
        execute_python_turn("Finish this execution.", "return") for _ in range(3)
    )
    async with scripted_inference(root, monkeypatch, turns):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            observations: list[set[str]] = []
            for index in range(3):
                await converse(host, context_id, f"Complete request {index}")
                response = await host.http.get(
                    f"/ui-api/v1/contexts/{context_id}/events"
                )
                assert response.status_code == 200, response.text
                records = response.json()
                runtime = [item for item in records if item["origin"] == "runtime"]
                assert len(runtime) == 2
                observations.append({item["event_id"] for item in runtime})
            assert observations[0] == observations[1] == observations[2]
