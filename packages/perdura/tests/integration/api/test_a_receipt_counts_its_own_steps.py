"""A work item's receipt counts every Step it served."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

# Each Step ends without returning, so the next one continues the item.
_TURNS = (
    execute_python_turn(
        "Take the first sample.",
        'item = await work.create("Sample the reading three times", refs=[me.context], done_when="Three samples are recorded.")\n'
        "await item.start()\n"
        "samples = [1]",
    ),
    execute_python_turn(
        "Take the second sample.",
        "samples.append(2)",
    ),
    execute_python_turn(
        "Take the last sample and finish.",
        "samples.append(3)\nawait item.complete()\nreturn True",
    ),
)

_FIGURES = ("code_run_count", "active_seconds", "input_tokens", "output_tokens")


async def test_a_receipt_counts_every_step_its_item_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path / "instance", monkeypatch, _TURNS):
        async with open_lane_host(tmp_path / "instance") as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Sample the reading three times.",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("timed-samples"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=ContextId(context_id),
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase is RunPhase.SUCCEEDED
                and all(item.phase.is_terminal for item in snapshot.work.items),
                what="the sampling item and the workspace's Run to finish",
            )
            (item,) = (item.work_item_id for item in state.work.items)
            assert len(state.steps) == len(_TURNS)
            # Every Step served the item, the continued ones included.
            assert {step.work_item_ids for step in state.steps} == {(item,)}

            listed = await host.http.get(f"/ui-api/v1/contexts/{context_id}/receipts")
            assert listed.status_code == 200, listed.text
            directory = listed.json()
            (row,) = directory["items"]
            receipt = row["summary"]
            totals = directory["totals"]

            # The item served every Step, so its three figures are the
            # workspace's: the same Steps, their time and their requests.
            assert receipt["code_run_count"] == len(state.steps)
            assert receipt["input_tokens"] == totals["input_tokens"] > 0
            assert receipt["output_tokens"] == totals["output_tokens"] > 0
            assert receipt["active_seconds"] == pytest.approx(totals["active_seconds"])
            assert receipt["active_seconds"] > 0

            detail = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/receipts/{item}"
            )
            assert detail.status_code == 200, detail.text
            opened = detail.json()["item"]["summary"]
            assert {key: opened[key] for key in _FIGURES} == {
                key: receipt[key] for key in _FIGURES
            }
