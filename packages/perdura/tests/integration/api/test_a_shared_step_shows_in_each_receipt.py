"""A Step that served two Work items shows in both receipts and counts once."""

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

# The last Step creates the second item, delivers it and completes the first.
_TURNS = (
    execute_python_turn(
        "Start the build.",
        'build = await work.create("Build the report", refs=[opening_request], done_when="The report is built.")\n'
        "await build.start()",
        opening_reference=True,
    ),
    execute_python_turn("Draft the report.", "draft = 1"),
    execute_python_turn("Check the draft.", "checked = draft + 1"),
    execute_python_turn(
        "Deliver the summary and finish.",
        'summary = await work.create("Summarise the report", refs=[opening_request], done_when="The summary is sent.")\n'
        "await summary.start()\n"
        "await summary.complete()\n"
        "await build.complete()\n" + return_expression("True"),
        opening_reference=True,
    ),
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The fixed Agent script creates, starts and settles two WorkItems around fixed code results; it launches no process or dependency installation.",
)
async def test_a_shared_step_counts_in_each_receipt_and_once_in_statistics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with scripted_inference(tmp_path / "instance", monkeypatch, _TURNS):
        async with open_lane_host(tmp_path / "instance") as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Build the report and summarise it.",
                    spec=ContextCreateSpec(model_id=SCRIPTED_MODEL_ID, mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("shared-step"),
            )
            assert isinstance(created, Success), created
            context_id = str(created.unwrap().context_id)
            state = await wait_for_context_state(
                host_server_state(host.app),
                context_id=ContextId(context_id),
                predicate=lambda snapshot: bool(snapshot.runs)
                and snapshot.runs[-1].phase is RunPhase.SUCCEEDED
                and all(item.phase.is_terminal for item in snapshot.work.items),
                what="both Work items and the workspace's Run to finish",
            )
            build_item, summary_item = state.work.items
            build, summary = build_item.work_item_id, summary_item.work_item_id
            opening = opening_work_reference(state)
            assert all(
                tuple(ref.message_id for ref in item.refs) == (opening,)
                for item in (build_item, summary_item)
            )
            scopes = (
                tuple(code.work_item_ids for code in state.code_runs.records)
                if native_execution()
                else tuple(step.work_item_ids for step in state.steps)
            )
            assert len(scopes) == len(_TURNS)
            assert set(scopes[-1]) == {build, summary}
            if native_execution():
                assert scopes[:-1] == ((build,), (), ())
            else:
                assert scopes.count((build,)) == len(scopes) - 1

            listed = await host.http.get(f"/ui-api/v1/contexts/{context_id}/receipts")
            assert listed.status_code == 200, listed.text
            directory = listed.json()
            rows = {row["work_item_id"]: row["summary"] for row in directory["items"]}
            shared, served_all = rows[summary], rows[build]

            # The second item's receipt shows the Step it was created and
            # delivered in, and the first item's receipt includes it too.
            assert shared["code_run_count"] == 1
            assert shared["active_seconds"] > 0
            assert shared["input_tokens"] > 0
            assert shared["output_tokens"] > 0
            assert shared["elapsed_seconds"] > 0
            assert (shared["cost"], shared["cost_basis"]) != (0, "billed")
            assert served_all["code_run_count"] == len(scopes) - (
                2 if native_execution() else 0
            )
            assert served_all["input_tokens"] > shared["input_tokens"]
            assert served_all["active_seconds"] > shared["active_seconds"]

            # Workspace and global statistics count the shared Step once.
            totals = directory["totals"]
            assert totals["code_run_count"] == len(scopes)
            if native_execution():
                unassigned = directory["unattributed"]
                assert unassigned["code_run_count"] == 2
                # The shared CodeRun belongs to both receipts, but the total
                # counts it once and includes the two unassigned code calls.
                assert (
                    shared["code_run_count"]
                    + served_all["code_run_count"]
                    + unassigned["code_run_count"]
                    - 1
                    == totals["code_run_count"]
                )
                for field in ("input_tokens", "output_tokens"):
                    assert unassigned[field] > 0
                    assert served_all[field] + unassigned[field] == totals[field]
                assert served_all["active_seconds"] + unassigned[
                    "active_seconds"
                ] == pytest.approx(totals["active_seconds"])
            else:
                assert shared["code_run_count"] + served_all["code_run_count"] > len(
                    scopes
                )
                assert totals["input_tokens"] >= served_all["input_tokens"]
                assert totals["input_tokens"] < (
                    served_all["input_tokens"] + shared["input_tokens"]
                )
                assert totals["active_seconds"] >= served_all["active_seconds"]
            context_summary = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/summary"
            )
            assert context_summary.status_code == 200, context_summary.text
            assert context_summary.json()["code_run_count"] == len(scopes)
            assert context_summary.json()["input_tokens"] == totals["input_tokens"]

            since = totals["created_at"]
            until = shared["outcome_at"] + 1
            period = await host.http.get(
                "/ui-api/v1/receipts/period",
                params=[
                    ("since", since),
                    ("until", until),
                    ("day_starts", since),
                    ("day_starts", until),
                ],
            )
            assert period.status_code == 200, period.text
            assert period.json()["code_run_count"] == len(scopes)

            detail = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/receipts/{summary}"
            )
            assert detail.status_code == 200, detail.text
            figures = (
                "code_run_count",
                "active_seconds",
                "elapsed_seconds",
                "input_tokens",
                "output_tokens",
                "cost",
                "cost_basis",
            )
            opened = detail.json()["item"]["summary"]
            assert {key: opened[key] for key in figures} == {
                key: shared[key] for key in figures
            }
