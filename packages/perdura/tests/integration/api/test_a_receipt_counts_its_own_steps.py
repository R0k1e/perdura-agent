"""A work item's receipt counts every Step it served."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.execution_path import native_execution
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    execute_python_turn,
    opening_work_reference,
    return_expression,
    scripted_inference,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.primitive.identities import ContextId
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]

# Each Step ends without returning, so the next one continues the item.
_TURNS = (
    execute_python_turn(
        "Take the first sample.",
        'item = await work.create("Sample the reading three times", refs=[opening_request], done_when="Three samples are recorded.")\n'
        "await item.start()\n"
        "samples = [1]",
        opening_reference=True,
    ),
    execute_python_turn(
        "Take the second sample.",
        "samples.append(2)",
    ),
    execute_python_turn(
        "Take the last sample and finish.",
        "samples.append(3)\nawait item.complete()\n" + return_expression("True"),
    ),
)

_FIGURES = ("code_run_count", "active_seconds", "input_tokens", "output_tokens")


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script creates and settles a WorkItem around fixed code results; it launches no process or dependency installation.",
)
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
            (work_item,) = state.work.items
            item = work_item.work_item_id
            opening = opening_work_reference(state)
            assert tuple(ref.message_id for ref in work_item.refs) == (opening,)
            scopes = (
                tuple(code.work_item_ids for code in state.code_runs.records)
                if native_execution()
                else tuple(step.work_item_ids for step in state.steps)
            )
            assert len(scopes) == len(_TURNS)
            if native_execution():
                # Only code that changes the item serves it; the pure Python
                # sampling call remains an unassigned CodeRun.
                assert scopes == ((item,), (), (item,))
            else:
                assert set(scopes) == {(item,)}

            listed = await host.http.get(f"/ui-api/v1/contexts/{context_id}/receipts")
            assert listed.status_code == 200, listed.text
            directory = listed.json()
            (row,) = directory["items"]
            receipt = row["summary"]
            totals = directory["totals"]

            if native_execution():
                unassigned = directory["unattributed"]
                assert receipt["code_run_count"] == 2
                assert unassigned["code_run_count"] == 1
                assert totals["code_run_count"] == 3
                for field in ("input_tokens", "output_tokens"):
                    assert receipt[field] > 0 and unassigned[field] > 0
                    assert receipt[field] + unassigned[field] == totals[field]
                assert receipt["active_seconds"] + unassigned[
                    "active_seconds"
                ] == pytest.approx(totals["active_seconds"])
            else:
                # The item served every Step, so its figures are the workspace's.
                assert receipt["code_run_count"] == len(scopes)
                assert receipt["input_tokens"] == totals["input_tokens"] > 0
                assert receipt["output_tokens"] == totals["output_tokens"] > 0
                assert receipt["active_seconds"] == pytest.approx(
                    totals["active_seconds"]
                )
            assert receipt["active_seconds"] > 0

            detail = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/receipts/{item}"
            )
            assert detail.status_code == 200, detail.text
            opened = detail.json()["item"]["summary"]
            assert {key: opened[key] for key in _FIGURES} == {
                key: receipt[key] for key in _FIGURES
            }
