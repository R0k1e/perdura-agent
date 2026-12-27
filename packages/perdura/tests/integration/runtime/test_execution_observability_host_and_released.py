"""Real-Host and upgraded released-store tests for execution observability and namespace."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    execute_python_turn,
    scripted_inference,
)
from helpers.resident_contexts import returned, until
from helpers.tool_sandbox_lane_support import execute_agent_program
from helpers.usage_outputs import cli_usage_outputs, priced_inference
from perdura.abi.json import is_string_object_dict
from perdura.kernel.context.rows import INFERENCE
from perdura.primitive.identities import ContextId

pytestmark = pytest.mark.anyio

_RELEASED = Path(__file__).parents[2] / "fixtures/persisted/released_step_work_1"


async def test_real_host_execution_totals_match_usage_and_observe_and_namespace_shows_values_and_handles(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "instance"
    turns = (
        execute_python_turn(
            "Create a saved value, an unsaved lock, and an open WorkItem Handle.",
            """import threading
answer = 42
live_lock = threading.Lock()
open_work = await work.create("Audit Q4 numbers")""",
        ),
        "Done.",
        # The new base reminds an idle Agent that still has an open WorkItem.
        "Keeping the work item open for review.",
    )

    async with priced_inference(root, turns):
        async with open_lane_host(root) as host:
            result = await execute_agent_program(
                host.sdk,
                "Create state and finish.",
            )
            context_id = result.context_id
            await until(
                host,
                ContextId(context_id),
                lambda rows: returned(rows) and len(rows.all(INFERENCE)) == 2,
                "the end of the inference that the reminder starts",
            )
            inferences_resp = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/inferences"
            )
            assert inferences_resp.status_code == 200, inferences_resp.text
            items = inferences_resp.json()["items"]
            assert len(items) >= 1
            # The first execution (oldest) ran the Python code and finished.
            execution = items[-1]
            inference_id = execution["inference_id"]

            obs_resp = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/inferences/{inference_id}/observability"
            )
            assert obs_resp.status_code == 200, obs_resp.text
            obs = obs_resp.json()

            ctx_obs_resp = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/observability"
            )
            assert ctx_obs_resp.status_code == 200, ctx_obs_resp.text
            ctx_obs = ctx_obs_resp.json()

            usage_resp = await host.http.get(
                "/ui-api/v1/diagnostics/usage",
                params={"context_id": context_id, "inference_id": inference_id},
            )
            assert usage_resp.status_code == 200, usage_resp.text
            usage = usage_resp.json()["summary"]

            ns_resp = await host.http.get(f"/ui-api/v1/contexts/{context_id}/namespace")
            assert ns_resp.status_code == 200, ns_resp.text
            namespace = ns_resp.json()

    cli = await cli_usage_outputs(root, context_id, capsys)
    cli_context_summary = cli["cli_context"]["summary"]

    # Execution observability turns exist in order with real usage and measured durations.
    assert obs["total_turns"] == 2
    assert len(obs["turns"]) == 2
    assert obs["turns"][0]["input_tokens"] > 0
    assert obs["turns"][0]["output_tokens"] > 0
    assert obs["turns"][0]["model_ms"] is not None
    assert obs["turns"][0]["code_ms"] is not None
    assert obs["turns"][0]["status"] == "succeeded"
    assert obs["turns"][1]["input_tokens"] > 0
    assert obs["turns"][1]["output_tokens"] > 0
    assert obs["turns"][1]["code_ms"] is None

    # Server totals equal UsageView and perdura observe identically.
    summary = obs["summary"]
    assert summary["usage"]["input_tokens"] == usage["total_input_tokens"]
    assert summary["usage"]["cached_input_tokens"] == usage["total_cached_input_tokens"]
    assert summary["usage"]["output_tokens"] == usage["total_output_tokens"]
    assert summary["usage"]["cost_basis"] == usage["cost_basis"] == "estimated"
    assert summary["usage"]["total_cost"] > 0
    assert summary["usage"]["total_cost"] == pytest.approx(usage["total_cost"])
    assert summary["model_ms"] is not None and summary["model_ms"] >= 0
    assert summary["code_ms"] is not None and summary["code_ms"] >= 0
    assert ctx_obs["usage"]["input_tokens"] == cli_context_summary["total_input_tokens"]
    assert (
        ctx_obs["usage"]["cached_input_tokens"]
        == cli_context_summary["total_cached_input_tokens"]
    )
    assert (
        ctx_obs["usage"]["output_tokens"] == cli_context_summary["total_output_tokens"]
    )
    assert ctx_obs["usage"]["cost_basis"] == cli_context_summary["cost_basis"]
    assert ctx_obs["usage"]["total_cost"] == pytest.approx(
        cli_context_summary["total_cost"]
    )
    assert (
        ctx_obs["model_ms"] is not None and ctx_obs["model_ms"] >= summary["model_ms"]
    )
    assert ctx_obs["code_ms"] == summary["code_ms"]

    # Namespace reports saved variable, unsaved lock, and live open WorkItem Handle with since timestamp.
    by_var = {item["name"]: item for item in namespace["variables"]}
    assert by_var["answer"]["type_label"] == "int"
    assert by_var["answer"]["excerpt"] == "42"
    assert by_var["answer"]["saved"] is True
    assert by_var["live_lock"]["saved"] is False
    assert by_var["live_lock"]["unsaved_kind"] == "unserializable"

    by_handle = {item["name"]: item for item in namespace["handles"]}
    assert "open_work" in by_handle
    assert by_handle["open_work"]["open"] is True
    assert by_handle["open_work"]["reference"] == "present"
    assert by_handle["open_work"]["since"] is not None
    assert by_handle["open_work"]["details"]["goal"] == "Audit Q4 numbers"


async def test_released_store_after_upgrade_exposes_execution_turns_and_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "three_steps_instance"
    shutil.copytree(_RELEASED / "three_steps" / "instance", root)
    ids = json.loads((_RELEASED / "three_steps" / "identities.json").read_text())
    assert is_string_object_dict(ids)
    context_id = str(ids["context_id"])

    async with scripted_inference(root, monkeypatch, ()) as inference:
        async with open_lane_host(root) as host:
            inferences = (
                await host.http.get(f"/ui-api/v1/contexts/{context_id}/inferences")
            ).json()["items"]
            (execution,) = inferences
            inf_id = execution["inference_id"]

            obs_resp = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/inferences/{inf_id}/observability"
            )
            assert obs_resp.status_code == 200, obs_resp.text
            obs = obs_resp.json()

            code_runs_resp = await host.http.get(
                f"/ui-api/v1/contexts/{context_id}/code-runs",
                params={"inference_id": inf_id},
            )
            assert code_runs_resp.status_code == 200, code_runs_resp.text
            code_runs = {
                item["code_run_id"]: item for item in code_runs_resp.json()["items"]
            }

            usage_resp = await host.http.get(
                "/ui-api/v1/diagnostics/usage",
                params={"context_id": context_id, "inference_id": inf_id},
            )
            assert usage_resp.status_code == 200, usage_resp.text
            usage = usage_resp.json()["summary"]
        assert inference.request_count == 0

    assert obs["total_turns"] == 3
    assert [turn["status"] for turn in obs["turns"]] == [
        "succeeded",
        "failed",
        "succeeded",
    ]
    for turn in obs["turns"]:
        expected_code_ms = (
            None
            if turn["code_run_id"] is None
            else code_runs[turn["code_run_id"]]["execution_ms"]
        )
        assert turn["code_ms"] == expected_code_ms
    assert obs["summary"]["usage"]["input_tokens"] == usage["total_input_tokens"]
    assert (
        obs["summary"]["usage"]["cached_input_tokens"]
        == usage["total_cached_input_tokens"]
    )
    assert obs["summary"]["usage"]["output_tokens"] == usage["total_output_tokens"]

    # Also verify upgraded released namespace_kinds store serves /namespace cleanly.
    ns_root = tmp_path / "namespace_kinds_instance"
    shutil.copytree(_RELEASED / "namespace_kinds" / "instance", ns_root)
    ns_ids = json.loads((_RELEASED / "namespace_kinds" / "identities.json").read_text())
    assert is_string_object_dict(ns_ids)
    ns_context_id = str(ns_ids["archived_workspace_id"])

    async with scripted_inference(ns_root, monkeypatch, ()) as inference:
        async with open_lane_host(ns_root) as host:
            ns_resp = await host.http.get(
                f"/ui-api/v1/contexts/{ns_context_id}/namespace"
            )
            assert ns_resp.status_code == 200, ns_resp.text
            ns = ns_resp.json()
        assert inference.request_count == 0

    assert ns["context_id"] == ns_context_id
    assert isinstance(ns["variables"], list)
    assert isinstance(ns["handles"], list)
