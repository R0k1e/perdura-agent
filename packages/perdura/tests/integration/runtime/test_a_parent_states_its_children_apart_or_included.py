"""Usage of one Context is its own; a workspace total includes its children."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from helpers.context_view import ContextView
from helpers.conversation_runs import converse
from helpers.goal_routed_inference import GoalRoutedInferenceServer
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, headers, open_lane_host
from helpers.queued_inference import (
    CutAfterUsageTurn,
    code_tool_turn,
    write_scripted_models,
)
from helpers.usage_outputs import PricedModel, cli_usage_outputs
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.observability import (
    InstanceUsageReportView,
    InstanceUsageTotalsView,
    UsageSummaryView,
    UsageView,
)
from perdura.contracts.dashboard.contexts import DashboardContextSummaryView
from perdura.contracts.dashboard.receipts import (
    DashboardReceiptPeriod,
    DashboardWorkspaceDirectoryView,
)
from perdura.primitive.identities import ContextId

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.contract_family("runtime.host"),
    pytest.mark.no_dashboard_release_input,
]

_PARENT = "Manage the helper."
_DONE = "Say you are ready."
_KEPT = "Keep a timer."
_PEER = "Work beside them."


@dataclass(frozen=True)
class Spent:
    input_tokens: int
    output_tokens: int
    failed_calls: int
    failed_input_tokens: int
    # A receipt counts only its failed calls.
    calls: int | None = None

    def __add__(self, other: Spent) -> Spent:
        return Spent(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.failed_calls + other.failed_calls,
            self.failed_input_tokens + other.failed_input_tokens,
            (self.calls or 0) + (other.calls or 0),
        )

    def as_receipt(self) -> Spent:
        return replace(self, calls=None)


def _answered(view: ContextView) -> bool:
    facts = view.inference_facts
    return bool(facts) and facts[-1].phase is RunPhase.SUCCEEDED


def _instance(totals: InstanceUsageTotalsView) -> Spent:
    assert totals.failed_calls is not None
    return Spent(
        totals.input_tokens,
        totals.output_tokens,
        totals.failed_calls.call_count,
        totals.failed_calls.input_tokens,
        totals.model_call_count,
    )


def _context(usage: UsageSummaryView) -> Spent:
    return Spent(
        usage.total_input_tokens,
        usage.total_output_tokens,
        usage.failed_calls.call_count,
        usage.failed_calls.input_tokens,
        usage.model_call_count,
    )


def _receipt(totals: DashboardReceiptPeriod | DashboardContextSummaryView) -> Spent:
    return Spent(
        totals.input_tokens,
        totals.output_tokens,
        totals.failed_calls.call_count,
        totals.failed_calls.input_tokens,
    )


async def _read(host: LaneHost, path: str, **params: str | float) -> bytes:
    response = await host.http.get(path, params=params)
    assert response.status_code == 200, (path, response.text)
    return response.content


async def _workspace(host: LaneHost, instructions: str, key: str) -> ContextId:
    created = await host.http.post(
        "/api/v1/contexts",
        json={
            "instructions": instructions,
            "spec": {"model_id": "fake-model", "mcp_servers": []},
        },
        headers=headers(key, key),
    )
    assert created.status_code == 200, created.text
    context_id = ContextId(str(created.json()["context_id"]))
    await _settled(host, context_id)
    return context_id


async def _settled(host: LaneHost, context_id: ContextId) -> None:
    await wait_for_context_state(
        host_server_state(host.app),
        context_id=str(context_id),
        predicate=_answered,
        what=f"the opening answer of {context_id}",
    )


async def _closed(host: LaneHost, context_id: ContextId) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=str(context_id),
        predicate=lambda view: view.record.lifecycle is ContextLifecycle.CLOSED,
        what="the finished child to close",
    )


async def test_a_context_counts_its_own_calls_and_a_workspace_includes_its_children(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with GoalRoutedInferenceServer() as inference:
        await write_scripted_models(tmp_path, inference.port, (PricedModel(),))
        for instructions, turns in {
            _PARENT: (
                code_tool_turn(
                    "Create two helpers.",
                    f"done = await agents.create({_DONE!r})\n"
                    f"kept = await agents.create({_KEPT!r})",
                ),
                "The helpers exist.",
            ),
            # Its work done, this child closes. The timer keeps the other one open.
            _DONE: (
                CutAfterUsageTurn(input_tokens=100, output_tokens=7),
                "Ready.",
                "Yes.",
            ),
            _KEPT: (
                503,
                code_tool_turn(
                    "Keep a timer.",
                    "timer = await events.subscribe("
                    "source=events.source.timer.every(86400.0, max_fires=3))",
                ),
                "Ready.",
            ),
            _PEER: (
                "Ready.",
                CutAfterUsageTurn(input_tokens=300, output_tokens=11),
                503,
                "Done.",
            ),
        }.items():
            for turn in turns:
                inference.enqueue_for(instructions, turn)
        async with open_lane_host(tmp_path) as host:
            parent = await _workspace(host, _PARENT, "parent")
            contexts = host_server_state(host.app).services.runtime.state.contexts
            children = {
                contexts.entry(child).intent.instructions: child
                for child in contexts.descendant_context_ids(parent)
            }
            done, kept = children[_DONE], children[_KEPT]
            await _settled(host, kept)
            peer = await _workspace(host, _PEER, "peer")
            await converse(host, str(peer), "Do the work")
            await _closed(host, done)
            # A message opens the finished child again; nothing happens after it.
            await converse(host, str(done), "Are you still ready?")
            closed = await _closed(host, done)

            own = {
                context_id: _context(
                    UsageView.model_validate_json(
                        await _read(
                            host,
                            "/ui-api/v1/diagnostics/usage",
                            context_id=str(context_id),
                        )
                    ).summary
                )
                for context_id in (parent, done, kept, peer)
            }
            summaries = {
                context_id: _receipt(
                    DashboardContextSummaryView.model_validate_json(
                        await _read(host, f"/ui-api/v1/contexts/{context_id}/summary")
                    )
                )
                for context_id in own
            }
            reports = [
                InstanceUsageReportView.model_validate_json(
                    await _read(host, "/ui-api/v1/observability/usage", **bounds)
                )
                for bounds in ({}, {"since": 0.0})
            ]
            whole = UsageView.model_validate_json(
                await _read(host, "/ui-api/v1/diagnostics/usage")
            ).summary
            directory = DashboardWorkspaceDirectoryView.model_validate_json(
                await _read(host, "/ui-api/v1/workspaces", include_home=1)
            )
            period = DashboardReceiptPeriod.model_validate_json(
                await _read(host, "/ui-api/v1/receipts/period", since=0.0, until=4e9)
            )
        offline = await cli_usage_outputs(tmp_path, str(done), capsys)

    # Each Context counts its own calls and nothing below or beside it.
    assert own == {
        parent: Spent(20, 10, 0, 0, calls=2),
        done: Spent(120, 17, 1, 100, calls=3),
        kept: Spent(20, 10, 1, 0, calls=3),
        peer: Spent(320, 21, 2, 300, calls=4),
    }
    assert summaries == {
        context_id: spent.as_receipt() for context_id, spent in own.items()
    }
    # A workspace states its children included, a peer apart.
    family = own[parent] + own[done] + own[kept]
    assert {home.context_id: _receipt(home.totals) for home in directory.home} == {
        parent: family.as_receipt(),
        peer: own[peer].as_receipt(),
    }
    (home,) = (home for home in directory.home if home.context_id == parent)
    assert closed.messages
    assert home.updated_at is not None
    assert home.updated_at >= closed.messages[-1].occurred_at
    assert len(home.triggers) == 1
    assert home.working is False
    for report in reports:
        rows = {row.context_id: row for row in report.workspaces}
        assert rows.keys().isdisjoint((done, kept))
        assert rows[parent].context_count == 3
        assert _instance(rows[parent].usage) == family
        assert rows[peer].context_count == 1
        assert _instance(rows[peer].usage) == own[peer]
        # Personal asked no model: the total holds every call once.
        assert _instance(report.total) == family + own[peer]
    assert _receipt(period) == (family + own[peer]).as_receipt()
    assert _context(whole) == family + own[peer]
    # The CLI counts the closed child the same once no Host runs.
    assert (
        _context(UsageView.model_validate(offline["cli_context"]).summary) == own[done]
    )
    for name in ("cli_instance", "cli_window"):
        stated = InstanceUsageReportView.model_validate(offline[name])
        assert _instance(stated.total) == family + own[peer], name
        (row,) = (row for row in stated.workspaces if row.context_id == parent)
        assert _instance(row.usage) == family, name
