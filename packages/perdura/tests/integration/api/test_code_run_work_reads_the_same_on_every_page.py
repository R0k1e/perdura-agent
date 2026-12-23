"""Work done by CodeRuns reads the same on every Dashboard page.

A temporary Host with scripted inference runs one task: two CodeRuns at the
same time, one of which fails, and a third that completes the WorkItem with a
file. Each page that shows the task is then read over HTTP.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from helpers.conversation_runs import personal_context_id, post_directed_message
from helpers.host_context_observation import parked, wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.json import JsonObject, JsonValue
from perdura.kernel.communication.models import InteractionRequestContent

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.execution")]

_READ_SALES = (
    "item = await work.create('Report the sales', done_when='report.md exists.')\n"
    "await item.start()\n"
    "print('sales read')\n"
    "42"
)
_READ_COSTS = "{'north': 30}['south']"
_DELIVER = (
    "from pathlib import Path\n"
    "report = Path(me.workspace) / 'report.md'\n"
    "report.write_text('North 40, south 2.')\n"
    "await item.complete(result='Costs are missing.', files=[report])"
)


def _rows(value: JsonValue) -> list[JsonObject]:
    assert isinstance(value, list)
    rows = []
    for row in value:
        assert isinstance(row, dict)
        rows.append(row)
    return rows


async def _read(host: LaneHost, path: str) -> JsonObject:
    response = await host.http.get(f"/ui-api/v1/{path}")
    assert response.status_code == 200, (path, response.text)
    return response.json()


@asynccontextmanager
async def _reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[LaneHost, str, str]]:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn(
                "Read the sales.", _READ_SALES, background=True, title="Read the sales"
            ),
            code_tool_turn(
                "Read the costs.", _READ_COSTS, background=True, title="Read the costs"
            ),
            "Both are being read.",
            code_tool_turn("Deliver it.", _DELIVER, title="Deliver the report"),
            "Delivered.",
            "Delivered.",
            "Delivered.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Report the sales")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: len(state.code_runs.settled) == 3
                and parked(state),
                what="the three CodeRuns and their Inferences to settle",
            )
            (item,) = state.work.items
            yield host, context, item.work_item_id


async def test_every_page_of_a_delivered_task_agrees_on_its_code_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _reported(tmp_path, monkeypatch) as (host, context, item_id):
        listed = _rows((await _read(host, f"contexts/{context}/code-runs"))["items"])
        assert {(row["title"], row["status"]) for row in listed} == {
            ("Read the sales", "succeeded"),
            ("Read the costs", "failed"),
            ("Deliver the report", "succeeded"),
        }
        by_title = {row["title"]: row for row in listed}
        sales = by_title["Read the sales"]
        # What the sandbox writes to hand over a displayed value is no Operation.
        assert [row["name"] for row in _rows(sales["operations"])] == [
            "work.create",
            "work.item.start",
        ], [
            row["args_excerpt"]
            for row in _rows(sales["operations"])
            if row["name"] == "file.read"
        ]
        costs = await _read(
            host,
            f"contexts/{context}/code-runs/{by_title['Read the costs']['code_run_id']}",
        )
        assert costs["code"] == _READ_COSTS
        failed = costs["code_run"]
        assert isinstance(failed, dict)
        assert failed["error"] == "KeyError: 'south'"

        receipt = await _read(host, f"contexts/{context}/receipts/{item_id}")
        item = receipt["item"]
        assert isinstance(item, dict)
        assert item["outcome"] == "delivered"
        summary = item["summary"]
        assert isinstance(summary, dict)
        assert summary["code_run_count"] == 2
        assert summary["active_seconds"] > 0
        assert summary["input_tokens"] > 0
        assert summary["output_tokens"] > 0
        directory = await _read(host, f"contexts/{context}/receipts")
        summaries = {
            row["work_item_id"]: row["summary"] for row in _rows(directory["items"])
        }
        # The read's own position and time are not part of the work.
        read_at = {"cursor", "observed_at"}
        assert {
            key: value
            for key, value in summaries[item_id].items()
            if key not in read_at
        } == {key: value for key, value in summary.items() if key not in read_at}
        (result,) = _rows(item["results"])
        assert [row["name"] for row in _rows(result["resources"])] == ["report.md"]

        work_item = await _read(host, f"contexts/{context}/work-items/{item_id}")
        assert [row["title"] for row in _rows(work_item["code_runs"])] == [
            "Read the sales",
            "Deliver the report",
        ]

        activity = _rows(
            (await _read(host, f"contexts/{context}/activity?filter=all&limit=50"))[
                "items"
            ]
        )
        (submission,) = (row for row in activity if row["kind"] == "result_submission")
        assert submission["work_item_id"] == item_id
        # A CodeRun delivered it, so no Inference is named as its source.
        assert submission["source_inference_id"] is None
        assert {
            row["code_run_id"] for row in activity if row["kind"] == "code_run"
        } == {row["code_run_id"] for row in listed}

        whole = await _read(host, f"contexts/{context}/summary")
        assert whole["code_run_count"] == 3


_DELIVER_TWICE = """\
from pathlib import Path

report = Path(me.workspace) / "report.md"
report.write_text("North 40, south 2.")
for title in ("Report the harvest", "Report the solstice"):
    item = await work.create(title, done_when="report.md is delivered.")
    await item.start()
    await item.complete(result=title, files=[report])
"""


async def test_each_task_keeps_its_own_delivery_of_an_identical_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (code_tool_turn("Deliver both.", _DELIVER_TWICE), "Both are delivered."),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Report both")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled),
                what="both deliveries",
            )
            (run,) = state.code_runs.settled
            assert run.traceback is None
            delivered = {}
            for item in state.work.items:
                receipt = await _read(
                    host, f"contexts/{context}/receipts/{item.work_item_id}"
                )
                shown = receipt["item"]
                assert isinstance(shown, dict)
                assert shown["summary"]["code_run_count"] == 1
                (result,) = _rows(shown["results"])
                assert result["title"] == item.goal
                assert result["work_item_id"] == item.work_item_id
                (resource,) = _rows(result["resources"])
                delivered[item.goal] = (result["version"], resource["resource_id"])
            (harvest, harvest_file) = delivered["Report the harvest"]
            (solstice, solstice_file) = delivered["Report the solstice"]
            assert (harvest, solstice) == (1, 2)
            whole = await _read(host, f"contexts/{context}/summary")
            assert whole["code_run_count"] == 1
            digests = {
                state.resources.require(resource_id).digest
                for resource_id in (harvest_file, solstice_file)
            }
            assert len(digests) == 1
            submissions = [
                row
                for row in _rows(
                    (
                        await _read(
                            host, f"contexts/{context}/activity?filter=all&limit=50"
                        )
                    )["items"]
                )
                if row["kind"] == "result_submission"
            ]
            assert {row["work_item_id"] for row in submissions} == {
                item.work_item_id for item in state.work.items
            }


_ASK_FOR_ONE = """\
item = await work.create("Report the sales", done_when="report.md is delivered.")
await item.start()
await me.dashboard.request_confirmation("Sales", "Send the sales?")
"""
_ASK_FOR_A_DECLARED_ONE = """\
costs = await work.create("Report the costs", done_when="costs.md is delivered.")
harvest = await work.create("Report the harvest", done_when="harvest.md is delivered.")
await costs.start()
await harvest.start()
card = me.dashboard.request_confirmation("Harvest", "Send the harvest?")
await harvest.update(waiting_for=card)
await card
"""
_ASK_FOR_NONE = "await me.dashboard.request_confirmation('Tea', 'Take a break?')"


async def test_a_card_makes_the_task_it_was_asked_for_wait_on_the_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(
        tmp_path,
        monkeypatch,
        (
            code_tool_turn("Ask for sales.", _ASK_FOR_ONE, background=True),
            code_tool_turn(
                "Ask for the harvest.", _ASK_FOR_A_DECLARED_ONE, background=True
            ),
            code_tool_turn("Ask about tea.", _ASK_FOR_NONE, background=True),
            "I asked.",
        ),
    ):
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            await post_directed_message(host, context, "Report everything")
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context,
                predicate=lambda state: bool(state.code_runs.settled)
                or (
                    sum(
                        isinstance(message.content, InteractionRequestContent)
                        for message in state.communication.all_messages()
                    )
                    == 3
                    and any(item.waiting_for is not None for item in state.work.items)
                ),
                what="the three cards",
            )
            assert [run.traceback for run in state.code_runs.settled] == []
            outcomes = {}
            for item in state.work.items:
                receipt = await _read(
                    host, f"contexts/{context}/receipts/{item.work_item_id}"
                )
                shown = receipt["item"]
                assert isinstance(shown, dict)
                outcomes[item.goal] = shown["outcome"]
            assert outcomes == {
                "Report the sales": "needs_you",
                "Report the costs": "running",
                "Report the harvest": "needs_you",
            }


__all__: list[str] = []
