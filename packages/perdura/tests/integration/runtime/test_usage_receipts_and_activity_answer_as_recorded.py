"""Every output of usage, receipts and activity answers what was recorded."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.first_prompt import prompts_wait_for_messages
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import (
    CutAfterUsageTurn,
    ProviderRefusal,
    QueuedInferenceServer,
    ScriptedModel,
    code_tool_turn,
    write_scripted_models,
)
from helpers.recorded_reads import assert_recorded
from helpers.usage_outputs import (
    Output,
    PricedModel,
    cli_usage_outputs,
    host_usage_outputs,
)
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.no_dashboard_release_input,
]

_UNPRICED = "unpriced-model"
_TWO_ITEMS = """report = await work.create("Write the report", done_when="It is written.")
index = await work.create("Write the index", done_when="It is written.")
await report.complete(result="The report")
await index.complete()
"""
# An item left open would remind the Agent of it at a time of its own.
_CANCELLED_ITEM = """check = await work.create("Check the report", done_when="It is checked.")
await check.cancel()
"""


async def _unpriced_context(host: LaneHost) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Answer each message.",
            spec=ContextCreateSpec(model_id=_UNPRICED, mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey("recorded-unpriced"),
    )
    assert isinstance(created, Success), created
    context_id = str(created.unwrap().context_id)
    await converse(host, context_id, "Acknowledge")
    return context_id


def _by_title(report: Output) -> Output:
    """An Instance report lists workspaces by identity, which each run draws anew."""

    rows = report["workspaces"]
    assert isinstance(rows, list)
    return {**report, "workspaces": sorted(rows, key=lambda row: str(row["title"]))}


def _without_slot_change(report: Output) -> None:
    """Count the slot before the newest with it: a slot may end during the test."""

    before, newest = cast("list[dict[str, int | float]]", report["history"])[-2:]
    for figure, count in before.items():
        if isinstance(count, int):
            newest[figure] += count
            before[figure] = 0


def _check_system_size(observability: Output, request: object) -> None:
    """The system section includes the Agent's platform-specific sandbox notice."""

    assert isinstance(request, dict)
    messages = request["messages"]
    system, stable = messages[:2]
    assert system["role"] == "system"
    assert stable["role"] == "user"
    turns = observability["turns"]
    assert isinstance(turns, list)
    (turn,) = turns
    sections = turn["sections"]
    # The first two messages hold exactly system, standing and history.
    assert sections["system"] == (
        len(system["content"])
        + len(stable["content"])
        - sections["standing"]
        - sections["history"]
    )
    sections["system"] = "<size>"


async def _work_outputs(host: LaneHost, context_id: str) -> dict[str, Output]:
    """The reads of one Context that show its work rather than one sum."""

    context = f"/ui-api/v1/contexts/{context_id}"

    async def read(path: str) -> Output:
        response = await host.http.get(path)
        assert response.status_code == 200, (path, response.text)
        return response.json()

    outputs: dict[str, Output] = {}
    receipts = await read(f"{context}/receipts")
    for index, row in enumerate(receipts["items"]):
        item = row["work_item_id"]
        outputs[f"receipt {index}"] = await read(f"{context}/receipts/{item}")
        outputs[f"work item {index}"] = await read(f"{context}/work-items/{item}")
    for index, row in enumerate((await read(f"{context}/code-runs"))["items"]):
        outputs[f"code run {index}"] = await read(
            f"{context}/code-runs/{row['code_run_id']}"
        )
    outputs["activity"] = await read(f"{context}/activity")
    outputs["receipts in a range"] = await read(
        f"{context}/receipts?since=0&until=4000000000"
    )
    return outputs


@pytest.mark.usefixtures("recorded_zone")
async def test_every_output_answers_as_recorded(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    script = (
        "Ready.",
        CutAfterUsageTurn(input_tokens=100, output_tokens=7),
        code_tool_turn("Writing both.", _TWO_ITEMS),
        "Both are written.",
        503,
        code_tool_turn("Dropping the check.", _CANCELLED_ITEM),
        "The check is dropped.",
        ProviderRefusal(status=400, body={"error": {"message": "refused"}}),
    )
    with QueuedInferenceServer(script) as inference:
        await write_scripted_models(
            root, inference.port, (PricedModel(), ScriptedModel(model_id=_UNPRICED))
        )
        async with open_lane_host(root) as host:
            prompts_wait_for_messages(host, monkeypatch)
            workspace = await permitted_workspace_context(host)
            unpriced = await _unpriced_context(host)
            await converse(host, workspace, "Write the report and its index")
            await converse(host, workspace, "Drop the check")
            refused = await converse(host, workspace, "Say it once more")
            usage = await host_usage_outputs(host, workspace, refused)
            _check_system_size(
                usage["inference_observability"], inference.received_payloads[-1]
            )
            reads: dict[str, object] = {
                **usage,
                **await _work_outputs(host, workspace),
                **{
                    f"unpriced {name}": output
                    for name, output in (await _work_outputs(host, unpriced)).items()
                },
            }
            home = await host.http.get(
                "/ui-api/v1/workspaces", params={"include_home": True}
            )
            assert home.status_code == 200, home.text
            reads["home"] = home.json()
            history = await host.http.post("/ui-api/v1/activity/query", json={})
            assert history.status_code == 200, history.text
            activity = history.json()
            # Its sources come in the order of identities each run draws anew.
            activity["sources"].sort(
                key=lambda source: (
                    source["context_id"] != workspace,
                    source["context_id"] != unpriced,
                )
            )
            reads["global activity"] = activity
            for name, path in {
                "inference": f"contexts/{workspace}/inferences/{refused}",
                "instance diagnostics": "diagnostics/usage",
            }.items():
                response = await host.http.get(f"/ui-api/v1/{path}")
                assert response.status_code == 200, (name, response.text)
                reads[name] = response.json()
        reads |= await cli_usage_outputs(root, workspace, capsys)
        assert len(inference.received_payloads) == len(script)

    for name in (
        "diagnostics",
        "inference_diagnostics",
        "instance diagnostics",
        "cli_context",
    ):
        report = reads[name]
        assert isinstance(report, dict)
        _without_slot_change(report)
    for name in ("instance", "window", "cli_instance", "cli_window"):
        report = reads[name]
        assert isinstance(report, dict)
        reads[name] = _by_title(report)
    assert_recorded("usage_receipts_and_activity", reads)
