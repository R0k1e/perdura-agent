"""The calls of a model test are in the usage of the Instance, apart from its Contexts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from anyio import to_thread
from helpers.conversation_runs import converse, permitted_workspace_context
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    CutAfterUsageTurn,
    ProviderRefusal,
    QueuedInferenceServer,
    write_scripted_models,
)
from helpers.usage_outputs import PricedModel, preserve_process_logging
from perdura import __main__ as cli_entrypoint

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]

type Output = dict[str, object]


async def _read(host: LaneHost, path: str, **params: str | float) -> Output:
    response = await host.http.get(f"/ui-api/v1/{path}", params=params)
    assert response.status_code == 200, (path, response.text)
    return response.json()


async def _instance(host: LaneHost) -> tuple[Output, Output]:
    return (
        await _read(host, "observability/usage"),
        await _read(host, "observability/usage", since=0.0),
    )


def _number(totals: object, name: str) -> float:
    assert isinstance(totals, dict)
    value = totals[name]
    assert isinstance(value, int | float), (name, totals)
    return value


async def _test_model(host: LaneHost, port: int, key: str) -> Output:
    """Test an entry that is never saved, as the setup page does."""

    entry = PricedModel(model_id="unsaved-model").entry(port)
    tested = await host.http.post(
        "/ui-api/v1/setup/provider/test",
        json={
            "model_entry": {
                **entry.model_dump(mode="json", exclude_unset=True),
                "api_key": entry.api_key,
            }
        },
        headers=headers(key, key),
    )
    assert tested.status_code == 200, tested.text
    return tested.json()


def _receipt_figures(receipts: Output) -> dict[str, object]:
    """The receipt payload without the read-time clock fields."""

    def without_clock(section: object) -> object:
        if not isinstance(section, dict):
            return section
        return {
            key: value
            for key, value in section.items()
            if key not in {"observed_at", "elapsed_seconds"}
        }

    return {key: without_clock(value) for key, value in receipts.items()}


async def test_model_tests_are_counted_once_and_apart_from_the_contexts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    script = (
        "Ready.",
        "The unsaved model answers.",
        ProviderRefusal(status=400, body={"error": {"message": "refused"}}),
        CutAfterUsageTurn(input_tokens=100, output_tokens=7),
        "The saved model answers.",
    )
    with QueuedInferenceServer(script) as inference:
        await write_scripted_models(root, inference.port, (PricedModel(),))
        async with open_lane_host(root) as host:
            context_id = await permitted_workspace_context(host)
            await converse(host, context_id, "Say that you are ready")
            before, _ = await _instance(host)
            receipts = await _read(host, f"contexts/{context_id}/receipts")
            assert _number(before["outside_contexts"], "model_call_count") == 0

            answered = await _test_model(host, inference.port, "answered")
            assert answered["ok"] is True, answered
            one, _ = await _instance(host)
            # The entry was never saved, and its call has the price it stated.
            assert _number(one["outside_contexts"], "total_cost") > 0
            assert (await _test_model(host, inference.port, "refused"))["ok"] is False

            # Beside the running Host, in the same Instance: one loses its answer
            # after the provider measured it, one is answered.
            with preserve_process_logging():
                for exit_code, ok in ((2, False), (0, True)):
                    capsys.readouterr()
                    assert exit_code == await to_thread.run_sync(
                        cli_entrypoint.main,
                        ["--instance", str(root), "provider", "test"],
                    )
                    assert json.loads(capsys.readouterr().out)["ok"] is ok
            assert inference.request_count == len(script)

            whole, window = await _instance(host)
            for report in (whole, window):
                outside = report["outside_contexts"]
                assert _number(outside, "model_call_count") == 4
                assert isinstance(outside, dict)
                assert outside["failed_calls"]["call_count"] == 2, outside
                assert _number(outside, "input_tokens") >= 100
            for name in ("model_call_count", "input_tokens", "output_tokens"):
                assert _number(whole["total"], name) == _number(
                    before["total"], name
                ) + _number(whole["outside_contexts"], name)
            hours = window["hours"]
            assert isinstance(hours, list)
            assert sum(
                _number(hour["usage"], "model_call_count") for hour in hours
            ) == (_number(window["total"], "model_call_count"))

            diagnostics = await _read(host, "diagnostics/usage")
            assert "unsaved-model" in json.dumps(diagnostics)
            of_context = await _read(host, "observability/usage", context_id=context_id)
            assert of_context["outside_contexts"] is None
            # The list also names Personal, in the order of the Context ids.
            rows = before["workspaces"]
            assert isinstance(rows, list)
            [workspace] = [row for row in rows if row["context_id"] == context_id]
            assert _number(workspace["usage"], "model_call_count") == 1
            assert of_context["total"] == workspace["usage"]
            assert _receipt_figures(
                await _read(host, f"contexts/{context_id}/receipts")
            ) == _receipt_figures(receipts)

        async with open_lane_host(root) as host:
            again, _ = await _instance(host)
            assert again["outside_contexts"] == whole["outside_contexts"]
