"""A page opens the store of a Context once, however much it asks of it."""

import sqlite3
from collections import Counter
from collections.abc import AsyncIterator
from functools import partial
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.context_store import SOURCE, ContextStore, open_context_store
from helpers.damaged_rows import damaged_rows
from helpers.dashboard_queries import dashboard_queries
from helpers.histories_on_rows import Workspaces
from helpers.long_context_reads import call_context
from helpers.native_external_runs import NativeExternalRuns, native_external_runs
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.resource_attachment import SubmittedResource
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_activity_queries import ContextActivityQueries
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.contracts.dashboard.contexts import DashboardContextAvailability
from perdura.infra.persistence.context.layout import context_store_path
from perdura.infra.runtime.context_activity_reads import LocalContextActivityReads
from perdura.kernel.context.metadata_commands import (
    CHANGE_CONTEXT_METADATA,
    ChangeContextMetadata,
)
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.now import context_now
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.context.work.messages import WORK_COMPLETED
from perdura.kernel.context.work.models import WorkCompleted, WorkResultVersion
from perdura.kernel.instance.context_provisioning import ContextProvisioningIntent
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.rows import CONTEXT_ROW_KIND
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    WorkItemId,
)

pytestmark = [pytest.mark.anyio, pytest.mark.no_dashboard_release_input]


class _Stores:
    """How often each store was opened, asked and closed."""

    def __init__(self) -> None:
        self.opened: Counter[Path] = Counter()
        self.asked: Counter[Path] = Counter()
        self.closed: Counter[Path] = Counter()


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> _Stores:
    seen, connect = _Stores(), sqlite3.connect

    class Seen(sqlite3.Connection):
        path = Path()

        def close(self) -> None:
            seen.closed[self.path] += 1
            super().close()

    def opened(database: str | Path, **options: object) -> sqlite3.Connection:
        connection = connect(database, factory=Seen, **options)
        path = Path(unquote(urlsplit(str(database)).path))
        connection.path = path
        seen.opened[path] += 1
        connection.set_trace_callback(lambda _sql: seen.asked.update((path,)))
        return connection

    monkeypatch.setattr(sqlite3, "connect", opened)
    return seen


async def _create(opened: NativeExternalRuns, *owners: ContextId) -> None:
    parent = opened.instance.state.contexts.personal_context_id
    assert parent is not None
    for owner in owners:
        await opened.provisioning.create(
            ContextProvisioningIntent(
                context_id=owner,
                parent_context_id=parent,
                layer=AgentRole.WORKSPACE,
                operation_id=OperationId(f"create:{owner}"),
                title=str(owner),
                instructions="Work",
                initial_declarations=ContextDeclarations(),
                initial_responsible=responsible_descriptor(owner),
                parent_endpoint=responsible_descriptor(parent),
            )
        )


OWNERS = tuple(ContextId(f"workspace-{index}") for index in range(5))


@pytest.fixture
async def restarted(
    tmp_path: Path, stores: _Stores
) -> AsyncIterator[NativeExternalRuns]:
    """Five Workspaces that nothing has opened since the Host started."""

    async with native_external_runs(tmp_path) as opened:
        await _create(opened, *OWNERS)
    async with native_external_runs(tmp_path, recover=True) as opened:
        for counted in (stores.opened, stores.asked, stores.closed):
            counted.clear()
        yield opened


def _queries(opened: NativeExternalRuns) -> ContextDashboardQueries:
    return dashboard_queries(
        opened.reads,
        clock=opened.instance.command_time,
        activity_queries=ContextActivityQueries(
            LocalContextActivityReads(
                contexts=opened.contexts,
                coordinator=opened.coordinator,
                reads=opened.reads,
            )
        ),
    )


@pytest.mark.parametrize("first", range(4))
async def test_the_list_opens_each_store_once_until_its_context_changes(
    tmp_path: Path, restarted: NativeExternalRuns, stores: _Stores, first: int
) -> None:
    queries = _queries(restarted)
    paths = {owner: context_store_path(tmp_path, owner) for owner in OWNERS}
    pages = (
        queries.directory,
        queries.attention,
        queries.workspace_applications,
        partial(queries.workspaces, include_home=True),
    )
    await pages[first](call_context())
    assert {stores.opened[path] for path in paths.values()} == {1}
    assert stores.closed == stores.opened
    # What is asked of one does not depend on how many others there are.
    assert len({stores.asked[path] for path in paths.values()}) == 1

    for page in pages:
        await page(call_context())
    stores.opened.clear()
    stores.asked.clear()
    for page in pages:
        await page(call_context())
    assert not stores.opened
    assert not stores.asked

    changed, *others = OWNERS
    record = (await restarted.contexts.now(changed)).record
    await restarted.contexts.submit(
        changed,
        Command(
            command_id=CommandId("rename"),
            name=CHANGE_CONTEXT_METADATA,
            data=ChangeContextMetadata(
                context_id=changed,
                expected_revision=record.revision,
                title="Renamed",
                message_id=MessageId("renamed"),
                occurred_at=restarted.instance.command_time(),
                source=SOURCE,
            ),
        ),
        deadline=create_local_deadline(RUNTIME_OBSERVATION_BUDGET_SECONDS),
    )
    listed = await queries.directory(call_context())
    titles = {item.context_id: item.title for item in listed.items}
    assert titles[changed] == "Renamed"
    assert not {paths[owner] for owner in others} & stores.opened.keys()


async def test_damage_at_rest_is_met_when_the_owner_opens(
    tmp_path: Path, restarted: NativeExternalRuns
) -> None:
    queries, (damaged, *healthy) = _queries(restarted), OWNERS
    await queries.directory(call_context())
    async with damaged_rows(tmp_path, damaged, CONTEXT_ROW_KIND):
        entry = restarted.instance.state.contexts.entry(damaged)
        assert entry is not None
        with pytest.raises(ContextRuntimeUnavailableError):
            await restarted.contexts.ensure_context(entry)
        listed = {
            item.context_id: item.availability
            for item in (await queries.directory(call_context())).items
        }
    assert listed[damaged] is DashboardContextAvailability.UNAVAILABLE
    assert {listed[owner] for owner in healthy} == {
        DashboardContextAvailability.AVAILABLE
    }


async def test_the_page_of_one_context_opens_its_store_once(
    tmp_path: Path, restarted: NativeExternalRuns, stores: _Stores
) -> None:
    queries, owner = _queries(restarted), OWNERS[0]
    for page in (
        queries.detail,
        queries.summary,
        queries.progress,
        queries.workspace_receipts,
    ):
        stores.opened.clear()
        await page(call_context(), owner)
        assert stores.opened[context_store_path(tmp_path, owner)] == 1


async def test_a_damaged_workspace_does_not_take_the_list_with_it(
    tmp_path: Path, restarted: NativeExternalRuns, stores: _Stores
) -> None:
    damaged, *healthy = OWNERS
    async with damaged_rows(tmp_path, damaged, CONTEXT_ROW_KIND):
        listed = {
            item.context_id: item
            for item in (await _queries(restarted).directory(call_context())).items
        }
    assert listed[damaged].availability is DashboardContextAvailability.UNAVAILABLE
    for owner in healthy:
        assert listed[owner].availability is DashboardContextAvailability.AVAILABLE
        assert listed[owner].lifecycle is ContextLifecycle.OPEN


async def test_a_delete_waits_for_no_page_and_leaves_it_no_store(
    tmp_path: Path, restarted: NativeExternalRuns, stores: _Stores
) -> None:
    owner = OWNERS[0]
    path = context_store_path(tmp_path, owner)
    async with restarted.contexts.reading(owner):
        await restarted.contexts.read(owner, context_now)
        assert (stores.opened[path], stores.closed[path]) == (1, 0)
        await restarted.contexts.quiesce(owner)
        assert stores.closed[path] == 1
        with pytest.raises(ContextRuntimeUnavailableError):
            await restarted.contexts.read(owner, context_now)
    assert (stores.opened[path], stores.closed[path]) == (1, 1)


async def _delivered(path: Path, owner: ContextId) -> ContextStore:
    """A Context whose work delivered twelve results."""

    store = await open_context_store(path, context_id=owner)

    def deliver(tx: ContextTransaction) -> None:
        # Its log begins with the results, and holds no opening.
        tx.put(tx.context.model_copy(update={"opened_message_id": None}))
        for number in range(1, 13):
            tx.fact(
                MessageId(f"{owner}-result-{number}"),
                WORK_COMPLETED,
                WorkCompleted(
                    work_item_id=WorkItemId("report"),
                    result=WorkResultVersion(
                        version=number,
                        goal="Report",
                        done_when=None,
                        title=f"Report {number}",
                        resources=(
                            SubmittedResource(
                                resource_id=ResourceId("body"), name="report.md"
                            ),
                        ),
                    ),
                ),
                at=OccurredAt(float(number)),
                source=SOURCE,
            )

    await store.step(deliver)
    return store


@pytest.mark.parametrize("limit", (3, 50))
async def test_an_activity_page_asks_once_for_all_its_entries(
    tmp_path: Path, limit: int
) -> None:
    owners = tuple(ContextId(name) for name in ("personal", "first", "second"))
    contexts = [await _delivered(tmp_path / f"{owner}.db", owner) for owner in owners]
    reads = Workspaces(*contexts)
    queries = ContextActivityQueries(reads)

    page = await queries.page(call_context(), owners[1], limit=limit)
    assert len(page.items) == min(limit, 12)
    assert reads.asked == [owners[1]]

    reads.asked.clear()
    feed = await queries.global_page(call_context(), limit=limit)
    assert len(feed.items) == min(limit, 36)
    # First for what each could show, then for how the page shows it.
    assert max(Counter(reads.asked).values()) <= 2
    for context in contexts:
        await context.log.close()
