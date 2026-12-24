"""Every output that states usage counts each provider call, failed ones apart."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import CutAfterUsageTurn, ProviderRefusal
from helpers.usage_outputs import (
    Output,
    cli_usage_outputs,
    host_usage_outputs,
    priced_inference,
)
from perdura.abi.observability import (
    FailedCallReason,
    FailedModelCallsView,
    InstanceUsageReportView,
    MeasuredCostView,
    UsageTotalsView,
    UsageView,
)
from perdura.abi.plugin.provider import CostBasis, ProviderErrorCode
from perdura.infra.telemetry.usage_file import UsageBucket, resolve_usage_file_path
from perdura.primitive.identities import ContextId
from pydantic import BaseModel, ConfigDict

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.host"),
    pytest.mark.no_dashboard_release_input,
]


class _Receipt(BaseModel):
    model_config = ConfigDict(extra="ignore")

    input_tokens: int
    output_tokens: int
    cost: float | None
    failed_calls: FailedModelCallsView
    measured_cost: MeasuredCostView
    unmeasured_call_count: int


class _Turn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    usage: _TurnUsage


class _TurnUsage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    input_tokens: int
    model_call_count: int
    failed_calls: FailedModelCallsView


class _Turns(BaseModel):
    model_config = ConfigDict(extra="ignore")

    items: tuple[_Turn, ...]


class _Observed(BaseModel):
    model_config = ConfigDict(extra="ignore")

    usage: UsageTotalsView


class _Export(BaseModel):
    model_config = ConfigDict(extra="ignore")

    input_tokens: int
    output_tokens: int
    request_count: int
    failed_requests: FailedModelCallsView


class _Wake(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model_calls: int
    input_tokens: int
    output_tokens: int
    failed_calls: FailedModelCallsView


class _Wakes(BaseModel):
    model_config = ConfigDict(extra="ignore")

    rows: tuple[_Wake, ...]


type Figures = tuple[int | None, int, int, FailedModelCallsView]


def _reasons(failed: FailedModelCallsView) -> dict[FailedCallReason | None, int]:
    return {row.reason: row.call_count for row in failed.by_reason}


def _host_figures(outputs: dict[str, Output]) -> dict[str, Figures]:
    """Calls, input, output and failed part, by the output that states them."""

    figures: dict[str, Figures] = {}
    for name in ("summary", "period"):
        receipt = _Receipt.model_validate(outputs[name])
        figures[name] = (
            None,
            receipt.input_tokens,
            receipt.output_tokens,
            receipt.failed_calls,
        )
    figures["diagnostics"] = _diagnostics(outputs["diagnostics"])
    observed = _Observed.model_validate(outputs["observability"]).usage
    figures["observability"] = (
        observed.model_call_count,
        observed.input_tokens,
        observed.output_tokens,
        observed.failed_calls,
    )
    figures["instance"] = _instance(outputs["instance"])
    figures["window"] = _instance(outputs["window"])
    return figures


def _diagnostics(output: Output) -> Figures:
    summary = UsageView.model_validate(output).summary
    return (
        summary.model_call_count,
        summary.total_input_tokens,
        summary.total_output_tokens,
        summary.failed_calls,
    )


def _instance(output: Output) -> Figures:
    total = InstanceUsageReportView.model_validate(output).total
    assert total.failed_calls is not None
    return (
        total.model_call_count,
        total.input_tokens,
        total.output_tokens,
        total.failed_calls,
    )


async def test_every_output_states_the_same_calls_with_the_failed_ones_apart(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    script = (
        CutAfterUsageTurn(input_tokens=100, output_tokens=7),
        "Hello.",
        503,
        "Again.",
        ProviderRefusal(status=400, body={"error": {"message": "refused"}}),
    )
    async with priced_inference(root, script) as inference:
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            greeted = await converse(host, context_id, "Greet me")
            retried = await host_usage_outputs(host, context_id, greeted)
            await converse(host, context_id, "Say it again")
            refused = await converse(host, context_id, "Say it once more")
            settled = await host_usage_outputs(host, context_id, refused)
        offline = await cli_usage_outputs(root, context_id, capsys)
        assert len(inference.received_payloads) == 5

    # A failed call the provider measured is in the tokens and in the cost.
    receipt = _Receipt.model_validate(retried["summary"])
    assert receipt.input_tokens == 110
    assert receipt.failed_calls.input_tokens == 100
    assert receipt.failed_calls.total_cost == pytest.approx(0.114)
    assert receipt.cost == pytest.approx(0.134)
    (turn,) = _Turns.model_validate(retried["turns"]).items
    assert turn.usage.model_call_count == 2
    assert turn.usage.input_tokens == 110
    assert turn.usage.failed_calls.input_tokens == 100

    figures = _host_figures(settled)
    figures["cli context"] = _diagnostics(offline["cli_context"])
    figures["cli instance"] = _instance(offline["cli_instance"])
    figures["cli window"] = _instance(offline["cli_window"])
    exported = _Export.model_validate(offline["cli_export"])
    figures["export"] = (
        exported.request_count,
        exported.input_tokens,
        exported.output_tokens,
        exported.failed_requests,
    )
    bucket = UsageBucket.model_validate(offline["usage_file"])
    assert bucket.failed_calls is not None
    figures["usage file"] = (
        bucket.model_calls,
        bucket.input_tokens,
        bucket.output_tokens,
        bucket.failed_calls,
    )
    for name, (calls, input_tokens, output_tokens, failed) in figures.items():
        assert calls in {None, 5}, name
        assert (input_tokens, output_tokens) == (120, 17), name
        assert failed.call_count == 3, name
        assert failed.unmeasured_call_count == 2, name
        assert (failed.input_tokens, failed.output_tokens) == (100, 7), name
        assert sum(_reasons(failed).values()) == 3, name
        assert None not in _reasons(failed), name
        assert _reasons(failed)[ProviderErrorCode.UNAVAILABLE] == 1, name
    wakes = _Wakes.model_validate(offline["cli_wakes"]).rows
    assert sum(row.model_calls for row in wakes) == 5
    assert sum(row.input_tokens for row in wakes) == 120
    assert sum(row.failed_calls.call_count for row in wakes) == 3
    # A call nobody measured is counted, and no cost is made up for it. The
    # cost of the others stays known beside it.
    for name in ("summary", "period"):
        receipt = _Receipt.model_validate(settled[name])
        assert receipt.cost is None, name
        assert receipt.unmeasured_call_count == 2, name
        assert receipt.measured_cost.total_cost == pytest.approx(0.154), name
    for name, cost in {
        "diagnostics": UsageView.model_validate(settled["diagnostics"]).summary,
        "cli context": UsageView.model_validate(offline["cli_context"]).summary,
        "cli model": UsageView.model_validate(offline["cli_context"]).by_model[0],
        "instance": InstanceUsageReportView.model_validate(settled["instance"]).total,
        "window": InstanceUsageReportView.model_validate(settled["window"]).total,
        "cli instance": InstanceUsageReportView.model_validate(
            offline["cli_instance"]
        ).total,
        "cli window": InstanceUsageReportView.model_validate(
            offline["cli_window"]
        ).total,
    }.items():
        assert cost.cost_basis is CostBasis.NONE, name
        assert cost.unmeasured_call_count == 2, name
        assert cost.measured_cost.total_cost == pytest.approx(0.154), name
        assert cost.measured_cost.cost_basis is CostBasis.ESTIMATED, name


async def test_an_hour_written_before_failed_calls_were_counted_stays_readable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "instance"
    root.mkdir()
    async with priced_inference(root, ("Hello.",)):
        async with open_lane_host(root) as host:
            context_id = await personal_context_id(host)
            await converse(host, context_id, "Greet me")
    path = resolve_usage_file_path(root)
    (line,) = path.read_text(encoding="utf-8").splitlines()
    written = UsageBucket.model_validate_json(line)
    earlier = {
        "context_id": ContextId(context_id),
        "hour": written.hour - 3600,
        "model_calls": 2,
        "input_tokens": 30,
        "cached_input_tokens": 0,
        "cache_write_input_tokens": 0,
        "output_tokens": 4,
        "priced_cost": 0.5,
        "unpriced_calls": 0,
        "estimated": False,
    }
    path.write_text(f"{json.dumps(earlier)}\n{line}\n", encoding="utf-8")

    outputs = await cli_usage_outputs(root, context_id, capsys)

    report = InstanceUsageReportView.model_validate(outputs["cli_window"])
    assert report.total.model_call_count == 3
    assert report.total.input_tokens == 40
    # The earlier hour never said which calls failed, so the total cannot.
    assert report.total.failed_calls is None
    before, after = report.hours
    assert before.usage.failed_calls is None
    assert before.usage.cost_basis is CostBasis.PRICE_TABLE
    assert after.usage.failed_calls == FailedModelCallsView()
