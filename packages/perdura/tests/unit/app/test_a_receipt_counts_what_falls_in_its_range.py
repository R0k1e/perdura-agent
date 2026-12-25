"""A receipt states what its work took inside any range, however it is cut."""

from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest
from helpers.dashboard_queries import dashboard_queries
from helpers.dated_receipt_history import DAY, END, FIRST, WORKSPACES, receipts
from helpers.histories_on_rows import (
    Workspaces,
    open_dated_workspace,
    open_worked_context,
)
from helpers.long_context_reads import call_context
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.primitive.identities import ContextId, OccurredAt, WorkItemId

pytestmark = pytest.mark.anyio

PERSONAL = ContextId("personal")
type Seed = Callable[..., Awaitable[ContextDashboardQueries]]


@pytest.fixture
async def seed(tmp_path: Path) -> AsyncIterator[Seed]:
    """Queries over Personal and these workspaces, each with three days of work."""

    built: list[Workspaces] = []

    async def build(*owners: ContextId) -> ContextDashboardQueries:
        personal = await open_worked_context(
            tmp_path / "personal.db", context_id=PERSONAL
        )
        stores = [
            (
                await open_dated_workspace(tmp_path / f"{owner}.db", owner, PERSONAL)
            ).store
            for owner in owners
        ]
        built.append(Workspaces(personal.store, *stores))
        return dashboard_queries(built[0], clock=lambda: OccurredAt(END + 3600))

    yield build
    for reads in built:
        for store in reads.stores.values():
            await store.log.close()


async def test_the_same_receipt_counts_only_activity_inside_each_day(
    seed: Seed,
) -> None:
    query = await seed(WORKSPACES[0])
    totals, (workspace,) = await receipts(query, None)
    spanning = next(row for row in workspace.items if row.goal == "Three days")
    days = []
    for day in range(3):
        start = FIRST + day * DAY
        period, (workspace,) = await receipts(query, (start, start + DAY))
        assert len(workspace.items) == 2
        assert (
            sum(row.summary.code_run_count for row in workspace.items)
            == period.code_run_count
        )
        assert sum(
            row.summary.active_seconds for row in workspace.items
        ) == pytest.approx(period.active_seconds, abs=1e-6)
        row = next(
            row for row in workspace.items if row.work_item_id == spanning.work_item_id
        )
        assert row.summary.code_run_count == 1
        assert row.summary.active_seconds > 0
        assert row.summary.cost is not None and row.summary.cost > 0
        days.append(row.summary)
    assert (
        spanning.summary.code_run_count == sum(day.code_run_count for day in days) == 3
    )
    assert spanning.summary.active_seconds == pytest.approx(
        sum(day.active_seconds for day in days), abs=1e-6
    )
    assert spanning.summary.cost == pytest.approx(sum(day.cost or 0 for day in days))
    assert totals.code_run_count == 12


async def test_receipt_edges_clip_active_time_and_keep_event_clocks(
    seed: Seed,
) -> None:
    query = await seed(WORKSPACES[0])
    # The first CodeRun is active from its model request, 1 s after 01:00.
    start = FIRST + 3601
    cut = start + 0.75
    terminal = FIRST + 3650
    bounds = ((start, cut), (cut, terminal), (terminal, terminal + 1))
    results = [await receipts(query, window) for window in bounds]
    full, (workspace,) = await receipts(query, (start, terminal + 1))
    (row,) = workspace.items
    assert row.summary.code_run_count == full.code_run_count == 1
    assert row.summary.active_seconds == pytest.approx(full.active_seconds)
    assert row.summary.cost == pytest.approx(full.cost)
    assert [period.code_run_count for period, _ in results] == [0, 0, 1]
    assert results[0][0].active_seconds == pytest.approx(0.75)
    assert sum(period.active_seconds for period, _ in results) == pytest.approx(
        full.active_seconds
    )
    assert sum(period.cost or 0 for period, _ in results) == pytest.approx(full.cost)
    for period, (workspace,) in results:
        (part,) = workspace.items
        assert part.work_item_id == row.work_item_id
        assert part.summary.code_run_count == period.code_run_count
        assert part.summary.active_seconds == pytest.approx(period.active_seconds)
        assert part.summary.cost == pytest.approx(period.cost)


async def test_every_page_states_the_same_sums_for_the_same_work(
    seed: Seed,
) -> None:
    query, call = await seed(*WORKSPACES[:2]), call_context()
    period, workspaces = await receipts(query, None)
    summaries = []
    for workspace in workspaces:
        summary = (await query.summary(call, workspace.context_id)).model_dump()
        summaries.append(summary)
        for row in workspace.items:
            page = await query.item_receipt(
                call, workspace.context_id, WorkItemId(row.work_item_id)
            )
            assert page.item.summary == row.summary
        for name in ("code_run_count", "input_tokens", "output_tokens", "cost"):
            stated = [getattr(row.summary, name) for row in workspace.items]
            assert sum(stated) == pytest.approx(summary[name]) and summary[name] > 0
        # No two items of this workspace were worked on at once.
        assert sum(row.summary.active_seconds for row in workspace.items) == (
            pytest.approx(summary["active_seconds"])
        )
    assert len(summaries) == 2
    assert period.code_run_count == sum(item["code_run_count"] for item in summaries)
    assert period.active_seconds == pytest.approx(
        sum(item["active_seconds"] for item in summaries)
    )
    assert period.cost == pytest.approx(sum(item["cost"] for item in summaries))
