"""Receipt contents survive rebuilding or a failed Context transaction."""

import asyncio
import shutil
import sqlite3
from contextlib import AsyncExitStack
from fractions import Fraction
from math import fsum, inf
from multiprocessing.connection import Connection
from pathlib import Path

import httpx
import perdura.infra.persistence.message_log.sqlite as sqlite_adapter
import pytest
from helpers.aging_context import CONTEXT_ID, open_aging_context
from helpers.context_definitions import context_message_registry
from helpers.dated_receipt_history import (
    DAY,
    END,
    FIRST,
    WORKSPACES,
    queries,
    receipts,
    seed,
)
from helpers.host_crash import hold_host_at_cut, kill_host_at_cut
from helpers.http_app import create_test_http_app, http_app_token
from helpers.long_context_reads import call_context
from helpers.native_aging_context import native_code_wake
from helpers.queued_inference import code_tool_turn
from helpers.recorded_run import run_and_record
from helpers.sqlite_transaction import sqlite_transaction
from perdura.abi.notice.message_definition import MessageScope
from perdura.app.context_receipt_period import ReceiptMeasures
from perdura.app.receipt_buckets import (
    BUCKET_SECONDS,
    ReceiptBuckets,
    Scope,
    overlap,
)
from perdura.app.receipt_code_run_facts import ReceiptCodeRunFact
from perdura.app.receipt_work_history import ReceiptWorkHistory
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.current_state import assemble_context_state
from perdura.kernel.context.work.commands import COMPLETE_WORK, CREATE_WORK, START_WORK
from perdura.kernel.context.work.models import (
    CompleteWorkItem,
    CreateWorkItem,
    StartWorkItem,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.messaging.actor_current_state import ActorStateOwnerId
from perdura.primitive.identities import ContextId, LogPosition, MessageId, WorkItemId
from pydantic import BaseModel, ConfigDict

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_RETAINED = Path(__file__).parents[2] / "fixtures/persisted/step_era_work_1"


@pytest.mark.parametrize("damage", ["absent", "old-digest"])
async def test_aged_native_receipts_survive_rebuilding(
    tmp_path: Path, damage: str
) -> None:
    item_id = WorkItemId("native-aged-item")
    async with open_aging_context(tmp_path) as context:
        await context.ask(
            "work-create",
            CREATE_WORK,
            CreateWorkItem(
                context_id=CONTEXT_ID,
                work_item_id=item_id,
                goal="Keep the aged receipts",
                origin=WorkItemOrigin.RUNTIME,
                initial_refs=(),
                message_id=MessageId("work-created"),
                occurred_at=context.tick(),
            ),
        )
        await context.ask(
            "work-start",
            START_WORK,
            StartWorkItem(
                work_item_id=item_id,
                message_id=MessageId("work-started"),
                occurred_at=context.tick(),
            ),
        )
        for number in range(12):
            await native_code_wake(context, f"wake-{number}")
        await context.ask(
            "work-complete",
            COMPLETE_WORK,
            CompleteWorkItem(
                work_item_id=item_id,
                message_id=MessageId("work-completed"),
                occurred_at=context.tick(),
            ),
        )
        state = await context.actor.complete_state()
        definitions = context.definitions

    path = tmp_path / "domain.db"
    store = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(CONTEXT_ID)),
    )
    try:
        work = await store.read_receipt_work(state.log_position)
        buckets = await store.read_receipt_buckets(state.log_position)
    finally:
        await store.close()
    assert work is not None
    assert any(
        item.item_id == item_id and item.terminal_at is not None for item in work.items
    )
    assert buckets is not None
    assert buckets.settled_count == 12
    assert buckets.rows == ReceiptBuckets.from_state(state).rows
    assert not state.steps

    with sqlite_transaction(path) as connection:
        if damage == "absent":
            connection.execute("DROP TABLE receipt_work")
            connection.execute("DROP TABLE receipt_bucket")
        else:
            connection.execute("UPDATE receipt_work SET structure_digest = ?", ("old",))
    reopened = await SQLiteMessageLog.open(
        path,
        definitions=definitions,
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(str(CONTEXT_ID)),
    )
    try:
        assert await reopened.read_receipt_work(state.log_position) == work
        recovered = await reopened.read_receipt_buckets(state.log_position)
        assert recovered is not None
        assert recovered.rows == buckets.rows
    finally:
        await reopened.close()


@pytest.mark.parametrize("damage", ["absent", "old-digest"])
async def test_aged_receipts_are_equal_after_rebuilding(
    tmp_path: Path, damage: str
) -> None:
    owner = WORKSPACES[0]
    async with AsyncExitStack() as stack:
        reads = await seed(tmp_path, stack, 60, owners=(owner,))
        call = call_context()
        query = queries(reads)
        ranges = (
            (FIRST, FIRST + DAY),
            (FIRST + DAY, FIRST + 2 * DAY),
            (FIRST + 2 * DAY, END),
            (FIRST + 3600.75, FIRST + 2 * DAY + 3601.25),
            None,
        )
        before = [await receipts(query, bounds) for bounds in ranges]
        shown = await query.item_receipt(
            call, owner, before[-1][1][0].items[0].work_item_id
        )
        assert before[-1][0].code_run_count == 240
        store = reads.logs[owner]
        path = store.path
        await store.close()
        with sqlite_transaction(path) as connection:
            if damage == "absent":
                connection.execute("DROP TABLE receipt_work")
                connection.execute("DROP TABLE receipt_bucket")
            else:
                connection.execute(
                    "UPDATE receipt_work SET structure_digest = ?", ("old",)
                )
        reopened = await SQLiteMessageLog.open(
            path,
            definitions=context_message_registry(),
            scope=MessageScope.CONTEXT,
            owner_id=ActorStateOwnerId(owner),
        )
        stack.push_async_callback(reopened.close)
        reads.logs[owner] = reopened
        reads.states[owner] = assemble_context_state(
            await reopened.read_complete_state()
        )
        query = queries(reads)
        assert [await receipts(query, bounds) for bounds in ranges] == before
        assert await query.item_receipt(call, owner, shown.item.work_item_id) == shown


class _ReceiptCut(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context_id: ContextId
    completion: MessageId


def _crash_between_fact_and_receipt(
    root: Path, connection: Connection, cut: str
) -> None:
    if cut != "native-before-receipt":
        raise ValueError("Unexpected receipt cut")
    write = sqlite_adapter.write_receipt_work_on

    def write_at_cut(
        database: sqlite3.Connection, position: LogPosition, history: ReceiptWorkHistory
    ) -> None:
        completed = next(
            (item for item in history.items if item.terminal_at is not None), None
        )
        if completed is not None:
            owner = database.execute("SELECT owner_id FROM actor_state_root").fetchone()
            if owner is None:
                raise ValueError("Receipt writer has no Context owner")
            hold_host_at_cut(
                connection,
                _ReceiptCut(
                    context_id=ContextId(owner[0]),
                    completion=completed.activity[-1],
                )
                .model_dump_json()
                .encode(),
            )
        write(database, position, history)

    async def run() -> None:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(sqlite_adapter, "write_receipt_work_on", write_at_cut)
            program = (
                'item = await work.create("Atomic receipt", done_when="The item is completed.")\n'
                "await item.start()\nawait item.complete()\n"
            )
            turn = code_tool_turn("Complete the receipt exercise.", program + "True")
            await run_and_record(
                root,
                monkeypatch,
                (turn,),
                task="Keep the Work completion with its receipt",
            )
        raise AssertionError("Work completion missed the transaction cut")

    asyncio.run(run())


async def _committed(instance: Path, proposed: _ReceiptCut) -> bool:
    """Whether the completion the Host proposed is in its Context's log."""

    store = await SQLiteMessageLog.open_read_only(
        context_store_path(instance, proposed.context_id),
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=ActorStateOwnerId(proposed.context_id),
        validate_history=False,
    )
    try:
        return await store.get(proposed.completion) is not None
    finally:
        await store.close()


async def _killed_before_receipt(instance: Path, cut: str) -> _ReceiptCut:
    """A store whose Host was killed after a completion, before its receipt."""

    if cut == "native-before-receipt":
        return _ReceiptCut.model_validate_json(
            await kill_host_at_cut(_crash_between_fact_and_receipt, instance, cut)
        )
    # A Step completed the item; the Step runtime wrote this store at the
    # commit its provenance names.
    retained = _RETAINED / "work_fact_before_receipt"
    shutil.copytree(retained / "instance", instance)
    for context in (instance / "contexts").iterdir():
        # The fixture's empty owned directories have no tracked files.
        for name in ("workspace", "shared", "resources"):
            (context / name).mkdir(exist_ok=True)
    return _ReceiptCut.model_validate_json((retained / "identities.json").read_text())


@pytest.mark.parametrize("cut", ["before-receipt", "native-before-receipt"])
async def test_crash_cannot_publish_a_work_fact_without_its_receipt(
    tmp_path: Path, cut: str
) -> None:
    instance = tmp_path / "instance"
    proposed = await _killed_before_receipt(instance, cut)
    # A retained Step-era store is read once a Host has opened and upgraded it.
    if cut == "native-before-receipt":
        assert not await _committed(instance, proposed)
    reopened = create_test_http_app(instance)
    async with reopened.router.lifespan_context(reopened):
        async with httpx.AsyncClient(
            headers={"Authorization": f"Bearer {http_app_token(reopened)}"},
            transport=httpx.ASGITransport(app=reopened),
            base_url="http://perdura.test",
        ) as http:
            directory = await http.get(
                f"/ui-api/v1/contexts/{proposed.context_id}/receipts"
            )
            assert directory.status_code == 200, directory.text
            (item,) = directory.json()["items"]
            assert item["goal"] == "Atomic receipt"
            assert item["outcome"] != "delivered"
            assert item["summary"]["outcome_at"] is None
    assert not await _committed(instance, proposed)


async def test_the_same_receipt_counts_only_activity_inside_each_day(
    tmp_path: Path,
) -> None:
    async with AsyncExitStack() as stack:
        reads = await seed(tmp_path, stack, 3, owners=(WORKSPACES[0],))
        query = queries(reads)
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
                row
                for row in workspace.items
                if row.work_item_id == spanning.work_item_id
            )
            assert row.summary.code_run_count == 1
            assert row.summary.active_seconds > 0
            assert row.summary.cost is not None and row.summary.cost > 0
            days.append(row.summary)
        assert (
            spanning.summary.code_run_count
            == sum(day.code_run_count for day in days)
            == 3
        )
        assert spanning.summary.active_seconds == pytest.approx(
            sum(day.active_seconds for day in days), abs=1e-6
        )
        assert spanning.summary.cost == pytest.approx(
            sum(day.cost or 0 for day in days)
        )
        assert totals.code_run_count == 12


async def test_receipt_edges_clip_active_time_and_keep_event_clocks(
    tmp_path: Path,
) -> None:
    async with AsyncExitStack() as stack:
        reads = await seed(tmp_path, stack, 3, owners=(WORKSPACES[0],))
        query = queries(reads)
        start = FIRST + 3600
        cut = start + 0.75
        terminal = start + 50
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
        assert sum(period.cost or 0 for period, _ in results) == pytest.approx(
            full.cost
        )
        for period, (workspace,) in results:
            (part,) = workspace.items
            assert part.work_item_id == row.work_item_id
            assert part.summary.code_run_count == period.code_run_count
            assert part.summary.active_seconds == pytest.approx(period.active_seconds)
            assert part.summary.cost == pytest.approx(period.cost)


def _bucket_sum(
    buckets: ReceiptBuckets, scope: Scope | None, since: float, until: float
) -> tuple[int, float, float, dict[tuple[str | None, str], Fraction]]:
    """Sum the kept evidence bucket by bucket, clipping partial buckets."""

    def matches(part_scope: Scope) -> bool:
        # An item reads every part that served it; () reads Steps with no item.
        if scope is None:
            return True
        return scope[0] in part_scope if scope else not part_scope

    steps, active, elapsed = 0, [], []
    cost: dict[tuple[str | None, str], Fraction] = {}
    for start, bucket in buckets.rows:
        if start + BUCKET_SECONDS <= since or start >= until:
            continue
        whole = since <= start and start + BUCKET_SECONDS <= until
        if scope is None:
            spans = bucket.active if bucket.combined is None else bucket.combined
            active.append(
                spans.seconds if whole else overlap(spans.spans, since, until)
            )
        for part in bucket.scopes:
            if not matches(part.scope):
                continue
            steps += sum(since <= at < until for at in part.terminal)
            if scope is not None:
                spans = part.active if scope else part.unowned_active
                active.append(
                    spans.seconds if whole else overlap(spans.spans, since, until)
                )
            elapsed.append(
                part.elapsed.seconds
                if whole
                else overlap(part.elapsed.spans, since, until)
            )
            for charge in part.charges:
                if since <= charge.terminal_at < until:
                    for call in charge.calls:
                        key = (charge.model_id, call.cost_basis.value)
                        cost[key] = cost.get(key, Fraction(0)) + Fraction(
                            call.total_cost
                        )
    return steps, fsum(active), fsum(elapsed), cost


def _with_shared_steps(
    facts: tuple[ReceiptCodeRunFact, ...],
) -> tuple[ReceiptCodeRunFact, ...]:
    """Let every fifth Step of the aged history also serve the next item."""
    items = sorted({owner for fact in facts for owner in fact.work_item_ids})
    shared = []
    for index, fact in enumerate(facts):
        if index % 5 == 4 and fact.work_item_ids:
            (owner,) = fact.work_item_ids
            other = items[(items.index(owner) + 1) % len(items)]
            fact = fact.model_copy(
                update={"work_item_ids": tuple(sorted({owner, other}))}
            )
        shared.append(fact)
    return tuple(shared)


async def _aged_buckets(
    tmp_path: Path, stack: AsyncExitStack, *, shared: bool
) -> ReceiptBuckets | None:
    owner = WORKSPACES[0]
    reads = await seed(tmp_path, stack, 60, owners=(owner,))
    state = reads.states[owner]
    if not shared:
        return await reads.logs[owner].read_receipt_buckets(state.log_position)
    facts = tuple(
        ReceiptCodeRunFact.from_step(state, step)
        for step in state.steps
        if step.terminal_at is not None
    )
    return ReceiptBuckets.from_rows(ReceiptBuckets().adding(_with_shared_steps(facts)))


@pytest.mark.parametrize("shared", [False, True], ids=["exclusive", "shared"])
async def test_every_range_reads_what_its_buckets_sum_to(
    tmp_path: Path, shared: bool
) -> None:
    async with AsyncExitStack() as stack:
        buckets = await _aged_buckets(tmp_path, stack, shared=shared)
        assert buckets is not None and len(buckets.starts) > 2
        ranges = (
            (0.0, inf),
            (FIRST, END),
            *((FIRST + day * DAY, FIRST + (day + 1) * DAY) for day in range(3)),
            (FIRST + 3600.75, FIRST + 2 * DAY + 3601.25),
            (FIRST + 3600.25, FIRST + 3600.5),
            (FIRST + 899.5, FIRST + 900.5),
            (FIRST + DAY, FIRST + DAY),
        )
        for scope in (None, (), *((item,) for item in buckets.owner_starts)):
            measures = ReceiptMeasures(buckets, scope, (), ())
            for since, until in ranges:
                steps, active, elapsed, cost = _bucket_sum(buckets, scope, since, until)
                assert measures.code_run_count(since, until) == steps
                assert measures.seconds(since, until) == active
                assert measures.elapsed(since, until) == elapsed
                assert {
                    (total.model_id, total.cost_basis.value): total.cost
                    for total in measures.usage(since, until).totals()
                } == {key: value for key, value in cost.items()}
        # Each item counts a shared Step; the Context counts it once.
        counted = sum(
            ReceiptMeasures(buckets, (item,), (), ()).code_run_count(0.0, inf)
            for item in buckets.owner_starts
        )
        whole = ReceiptMeasures(buckets, None, (), ()).code_run_count(0.0, inf)
        assert (counted > whole) is shared


@pytest.mark.parametrize("shared", [False, True], ids=["exclusive", "shared"])
async def test_receipts_kept_step_by_step_equal_a_rebuild(
    tmp_path: Path, shared: bool
) -> None:
    owner = WORKSPACES[0]
    async with AsyncExitStack() as stack:
        reads = await seed(tmp_path, stack, 60, owners=(owner,))
        state = reads.states[owner]
        kept = ReceiptBuckets()
        facts = tuple(
            ReceiptCodeRunFact.from_step(state, step)
            for step in state.steps
            if step.terminal_at is not None
        )
        if shared:
            facts = _with_shared_steps(facts)
        for fact in facts:
            kept = kept.with_rows(kept.adding((fact,)))
        # A scheduled shell dated before later buckets rewrites their totals.
        early = (FIRST + 1800.5, FIRST + 2700.25)
        kept = kept.with_rows(kept.adding((), (early,)))
        rebuilt = ReceiptBuckets.from_rows(ReceiptBuckets().adding(facts, (early,)))
        assert kept.rows == rebuilt.rows
        stored = await reads.logs[owner].read_receipt_buckets(state.log_position)
        assert stored is not None
        assert ReceiptMeasures(rebuilt, None, (), ()).seconds(
            0.0, inf
        ) == ReceiptMeasures(stored, None, (), ()).seconds(0.0, inf) + (
            early[1] - early[0]
        )
