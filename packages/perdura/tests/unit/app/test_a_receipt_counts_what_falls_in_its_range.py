"""A receipt states what its work took inside any range, however it is cut."""

from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest
from helpers.context_store import SOURCE
from helpers.damaged_rows import damaged_store_rows
from helpers.dashboard_queries import dashboard_queries
from helpers.dated_receipt_history import DAY, END, FIRST, WORKSPACES, receipts
from helpers.histories_on_rows import (
    ActivityReads,
    Workspaces,
    open_dated_workspace,
    open_worked_context,
)
from helpers.long_context_reads import call_context
from perdura.abi.execution.run_owned_operations import EventOperation
from perdura.abi.plugin.events import (
    EventFunctionAction,
    EventSubscriptionOrigin,
    SubscriptionId,
    TimerEverySource,
)
from perdura.abi.plugin.provider import CostBasis
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_activity_queries import ContextActivityQueries
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityCodeRun,
    DashboardWorkActivityEventFired,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunOrigin,
    CodeRunRecord,
    code_run_id_of,
    event_code_command_id,
)
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.models import (
    EventFired,
    EventSubscriptionRecord,
    HeldSubscription,
    event_action_id,
)
from perdura.kernel.context.rows import (
    CODE_RUN_RECORD,
    SUBSCRIPTION,
    ContextTransaction,
    context_record,
)
from perdura.kernel.context.work.records import WorkClock, WorkItemRecord, WorkPhase
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    WorkItemId,
)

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


async def test_item_receipt_reports_exact_count_for_300_firings_without_scanning(
    tmp_path: Path,
) -> None:
    owner = ContextId("workspace-firings")
    item_a, item_b = WorkItemId("item-a"), WorkItemId("item-b")
    sub_a, sub_other = SubscriptionId("sub-a"), SubscriptionId("sub-other")
    total_firings = 300
    personal = await open_worked_context(tmp_path / "personal.db", context_id=PERSONAL)
    workspace = await open_worked_context(
        tmp_path / "workspace.db",
        context_id=owner,
        parent=PERSONAL,
        layer=AgentRole.WORKSPACE,
    )
    try:
        base_time = workspace.time
        await workspace.store.step(
            lambda tx: tx.put(
                WorkItemRecord(
                    context_id=owner,
                    work_item_id=item_a,
                    goal="Count the crates",
                    phase=WorkPhase.COMPLETED,
                    clock=WorkClock(
                        created_at=OccurredAt(base_time + 1.0),
                        updated_at=OccurredAt(base_time + 400.0),
                        terminal_at=OccurredAt(base_time + 400.0),
                    ),
                ),
                WorkItemRecord(
                    context_id=owner,
                    work_item_id=item_b,
                    goal="Other work",
                    phase=WorkPhase.COMPLETED,
                    clock=WorkClock(
                        created_at=OccurredAt(base_time + 1.0),
                        updated_at=OccurredAt(base_time + 2.0),
                        terminal_at=OccurredAt(base_time + 2.0),
                    ),
                ),
                EventFunctionAction(name="tick", code="print('tick')"),
                EventSubscriptionRecord(
                    subscription=HeldSubscription(
                        subscription_id=sub_a,
                        owner_context_id=owner,
                        origin=EventSubscriptionOrigin.AGENT,
                        name="crate-timer",
                        source=TimerEverySource(seconds=1.0),
                        filesystem_source=None,
                        action=event_action_id(
                            EventFunctionAction(name="tick", code="print('tick')")
                        ),
                    ),
                    registered_at=OccurredAt(base_time),
                    registered_message_id=MessageId("reg-sub-a"),
                    fire_count=total_firings,
                ),
                EventFunctionAction(name="noisy", code="print('noisy')"),
                EventSubscriptionRecord(
                    subscription=HeldSubscription(
                        subscription_id=sub_other,
                        owner_context_id=owner,
                        origin=EventSubscriptionOrigin.AGENT,
                        name="other-timer",
                        source=TimerEverySource(seconds=1.0),
                        filesystem_source=None,
                        action=event_action_id(
                            EventFunctionAction(name="noisy", code="print('noisy')")
                        ),
                    ),
                    registered_at=OccurredAt(base_time),
                    registered_message_id=MessageId("reg-sub-other"),
                    fire_count=50,
                ),
            )
        )
        inference = await workspace.answers(await workspace.hears("start"))

        async def register_sub_a(claim: CodeRunClaim) -> None:
            op = await workspace.calls(claim, EventOperation.REGISTER.value, {})
            await workspace.returns(op, {"subscription_id": str(sub_a)})

        await workspace.thinks_and_runs(
            "run-a",
            inference,
            UsageMetrics(
                input_tokens=100,
                output_tokens=10,
                total_cost=0.001,
                cost_basis=CostBasis.PRICE_TABLE,
            ),
            ran=1.0,
            during=register_sub_a,
        )

        def attach_item(tx: ContextTransaction) -> None:
            record = tx.get(CODE_RUN_RECORD, "run-a")
            assert record is not None
            tx.put(record.model_copy(update={"work_item_ids": (item_a,)}))

        await workspace.store.step(attach_item)

        # Seed 300 real EventFired facts and 300 subscription CodeRunRecords (> 256).

        def commit_300_fires(tx: ContextTransaction) -> None:
            for ordinal in range(1, total_firings + 1):
                fired_at = OccurredAt(base_time + 10.0 + ordinal)
                fire_id = MessageId(f"fire-a-{ordinal}")
                fired = EventFired(
                    subscription_id=sub_a,
                    runs_code=True,
                )
                tx.fact(fire_id, EVENT_FIRED, fired, at=fired_at, source=SOURCE)
                code_run_id = code_run_id_of(event_code_command_id(fire_id))
                sub_msg_id = MessageId(f"sub-run-{ordinal}:submitted")
                tx.put(
                    CodeRunRecord(
                        seq=ordinal + 10,
                        code_run_id=code_run_id,
                        submitted_message_id=sub_msg_id,
                        submitted_at=OccurredAt(fired_at + 0.05),
                        origin=CodeRunOrigin.SUBSCRIPTION,
                        title="crate-timer",
                        subscription_id=sub_a,
                        fired_message_id=fire_id,
                        settled_at=OccurredAt(fired_at + 0.1),
                    )
                )

        await workspace.store.step(commit_300_fires)

        # Many firings of another subscription must never be scanned.
        def commit_other_fires(tx: ContextTransaction) -> None:
            for ordinal in range(1, 51):
                at = OccurredAt(base_time + 500.0 + ordinal)
                tx.fact(
                    MessageId(f"fire-other-{ordinal}"),
                    EVENT_FIRED,
                    EventFired(
                        subscription_id=sub_other,
                        runs_code=True,
                    ),
                    at=at,
                    source=SOURCE,
                )

        await workspace.store.step(commit_other_fires)

        class _CountingReads(ActivityReads):
            def __init__(self, *stores) -> None:
                super().__init__(*stores)
                self.named_pages = 0
                self.messages: list[MessageId] = []

            async def message(self, call, context_id, message_id):
                self.messages.append(message_id)
                return await super().message(call, context_id, message_id)

            async def named_time_page(self, *args, **kwargs):
                self.named_pages += 1
                return await super().named_time_page(*args, **kwargs)

        reads = _CountingReads(personal.store, workspace.store)
        dashboard_reads = Workspaces(personal.store, workspace.store)
        # Default candidate_budget=256 with 300 firings: must never scan EVENT_FIRED,
        # reads only the oldest and newest endpoint firings, and reports exact total 300.
        query = dashboard_queries(
            dashboard_reads,
            clock=lambda: OccurredAt(base_time + 1000.0),
            activity_queries=ContextActivityQueries(reads),
        )
        receipt = await query.item_receipt(call_context(), owner, item_a)
        fired_items = [
            item
            for item in receipt.activity
            if isinstance(item, DashboardWorkActivityEventFired)
        ]
        assert reads.named_pages == 0
        assert [item.message_id for item in fired_items] == [
            MessageId("fire-a-1"),
            MessageId("fire-a-300"),
        ]
        assert receipt.compatibility is False
        assert receipt.event_fire_counts == {MessageId("fire-a-1"): 299}
        total_reported = sum(
            receipt.event_fire_counts.get(item.message_id, 1) for item in fired_items
        )
        assert total_reported == 300
        assert not any(str(mid).startswith("fire-other-") for mid in reads.messages)

        # A damaged subscription leaves out its firings, and the rest is told.
        with damaged_store_rows(
            tmp_path / "workspace.db", SUBSCRIPTION.name, keys=(str(sub_a),)
        ):
            reduced = await query.item_receipt(call_context(), owner, item_a)
        assert reduced.event_fire_counts == {}
        assert reduced.item.summary.code_run_count == 1
    finally:
        await workspace.store.log.close()
        await personal.store.log.close()

    # Opening-item path (compatibility=True, single WorkItem opened with no person message)
    # also folds 300 firings to exact total 300 and exact CodeRun count 301 without scanning.
    opening_owner = ContextId("workspace-opening-firings")
    opening_item_id = WorkItemId("item-opening")
    sub_opening = SubscriptionId("sub-opening")
    personal_o = await open_worked_context(
        tmp_path / "personal-opening.db", context_id=PERSONAL
    )
    opening_ws = await open_worked_context(
        tmp_path / "workspace-opening.db",
        context_id=opening_owner,
        parent=PERSONAL,
        layer=AgentRole.WORKSPACE,
    )
    try:
        o_base = opening_ws.time
        o_record = await opening_ws.store.read(context_record)
        assert o_record.opened_message_id is not None
        opener = await opening_ws.goes_on(o_record.opened_message_id)

        await opening_ws.store.step(
            lambda tx: tx.put(
                WorkItemRecord(
                    context_id=opening_owner,
                    work_item_id=opening_item_id,
                    goal="Count crates from opening",
                    phase=WorkPhase.COMPLETED,
                    clock=WorkClock(
                        created_at=OccurredAt(o_base + 1.0),
                        updated_at=OccurredAt(o_base + 400.0),
                        terminal_at=OccurredAt(o_base + 400.0),
                    ),
                ),
                EventFunctionAction(name="tick", code="print('tick')"),
                EventSubscriptionRecord(
                    subscription=HeldSubscription(
                        subscription_id=sub_opening,
                        owner_context_id=opening_owner,
                        origin=EventSubscriptionOrigin.AGENT,
                        name="opening-timer",
                        source=TimerEverySource(seconds=1.0),
                        filesystem_source=None,
                        action=event_action_id(
                            EventFunctionAction(name="tick", code="print('tick')")
                        ),
                    ),
                    registered_at=OccurredAt(o_base),
                    registered_message_id=MessageId("reg-sub-opening"),
                    fire_count=total_firings,
                ),
            )
        )

        async def register_opening_sub(claim: CodeRunClaim) -> None:
            op = await opening_ws.calls(claim, EventOperation.REGISTER.value, {})
            await opening_ws.returns(op, {"subscription_id": str(sub_opening)})

        await opening_ws.thinks_and_runs(
            "run-opening",
            opener,
            UsageMetrics(
                input_tokens=100,
                output_tokens=10,
                total_cost=0.001,
                cost_basis=CostBasis.PRICE_TABLE,
            ),
            ran=1.0,
            during=register_opening_sub,
        )

        def attach_opening_item(tx: ContextTransaction) -> None:
            record = tx.get(CODE_RUN_RECORD, "run-opening")
            assert record is not None
            tx.put(record.model_copy(update={"work_item_ids": (opening_item_id,)}))

        await opening_ws.store.step(attach_opening_item)

        def commit_opening_fires(tx: ContextTransaction) -> None:
            for ordinal in range(1, total_firings + 1):
                fired_at = OccurredAt(o_base + 10.0 + ordinal)
                fire_id = MessageId(f"fire-o-{ordinal}")
                fired = EventFired(
                    subscription_id=sub_opening,
                    runs_code=True,
                )
                tx.fact(fire_id, EVENT_FIRED, fired, at=fired_at, source=SOURCE)
                code_run_id = code_run_id_of(event_code_command_id(fire_id))
                tx.put(
                    CodeRunRecord(
                        seq=ordinal + 10,
                        code_run_id=code_run_id,
                        submitted_message_id=MessageId(
                            f"o-sub-run-{ordinal}:submitted"
                        ),
                        submitted_at=OccurredAt(fired_at + 0.05),
                        origin=CodeRunOrigin.SUBSCRIPTION,
                        title="opening-timer",
                        subscription_id=sub_opening,
                        fired_message_id=fire_id,
                        settled_at=OccurredAt(fired_at + 0.1),
                    )
                )

        await opening_ws.store.step(commit_opening_fires)

        opening_reads = _CountingReads(personal_o.store, opening_ws.store)
        opening_query = dashboard_queries(
            Workspaces(personal_o.store, opening_ws.store),
            clock=lambda: OccurredAt(o_base + 1000.0),
            activity_queries=ContextActivityQueries(opening_reads),
        )
        opening_receipt = await opening_query.item_receipt(
            call_context(), opening_owner, opening_item_id
        )
        opening_fired = [
            item
            for item in opening_receipt.activity
            if isinstance(item, DashboardWorkActivityEventFired)
        ]
        opening_code_runs = [
            item
            for item in opening_receipt.activity
            if isinstance(item, DashboardWorkActivityCodeRun)
        ]
        assert opening_receipt.compatibility is True
        assert opening_reads.named_pages == 0
        assert [item.message_id for item in opening_fired] == [
            MessageId("fire-o-1"),
            MessageId("fire-o-300"),
        ]
        assert opening_receipt.event_fire_counts == {MessageId("fire-o-1"): 299}
        assert (
            sum(
                opening_receipt.event_fire_counts.get(item.message_id, 1)
                for item in opening_fired
            )
            == 300
        )
        assert opening_receipt.item.summary.code_run_count == 301
        assert all(
            run.inference_wake_message_id == MessageId("fire-o-1")
            for run in opening_code_runs
            if run.recorded_at > opening_fired[0].recorded_at
        )
    finally:
        await opening_ws.store.log.close()
        await personal_o.store.log.close()
