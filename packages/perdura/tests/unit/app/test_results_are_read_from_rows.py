"""What a Context's work delivered is asked of its rows, one line per file."""

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.work_rows import (
    completes,
    delivered,
    queued_inference,
    resource,
    work_item,
)
from perdura.abi.execution.context_operations import ContextCaller, ContextFetchRequest
from perdura.abi.result_reference import ResultVersionRef
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_agent_deliveries import ContextAgentDeliveries
from perdura.app.context_result_queries import ContextResultQueries
from perdura.kernel.context.code_run_state import ContextInferenceOrigin
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import RESULT_VERSION
from perdura.kernel.context.work.commands import COMPLETE_WORK, START_WORK
from perdura.kernel.context.work.item_rows import WORK_COMMANDS
from perdura.kernel.context.work.models import StartWorkItem
from perdura.kernel.context.work.publications import (
    PublishedResult,
    StoredResultVersion,
)
from perdura.kernel.context.work.records import WorkDelegation
from perdura.kernel.context.work.result_rows import released_results_owed
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    WorkItemId,
)

OPENER = ContextId("opener")
_CALL = cast("Any", None)


class _Reads:
    """One real store behind the port that also authorizes the caller."""

    def __init__(self, store: ContextStore) -> None:
        self._store = store

    async def read[AnswerT](
        self, *asked: ContextId | Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self._store.read(
            cast("Callable[[ContextRows], AnswerT]", asked[-1])
        )


class _Child(_Reads):
    async def validate_call(self, *_call: object) -> None: ...

    async def target(self, *_call: object) -> SimpleNamespace:
        return SimpleNamespace(record=SimpleNamespace(parent_context_id=OPENER))


async def _complete(
    store: ContextStore, name: str, message: str, *files: object, **fields: object
) -> None:
    await store.run(
        WORK_COMMANDS,
        COMPLETE_WORK,
        completes(name, message, files=files, **fields),
        command_id=message,
    )


async def _delivers(tmp_path: Path) -> ContextStore:
    """a.md twice by two items, then the second again under a new title."""

    first, second = resource("r1", body="one"), resource("r2", body="two")
    store = await open_context_store(
        tmp_path / "domain.db", first, second, work_item("plan"), work_item("other")
    )
    await _complete(
        store, "plan", "one", delivered("a.md", first), delivered("b.md", first)
    )
    await _complete(store, "other", "two", delivered("a.md", second), at=4.0)
    await store.run(
        WORK_COMMANDS,
        START_WORK,
        StartWorkItem(
            work_item_id=WorkItemId("other"),
            message_id=MessageId("again"),
            occurred_at=OccurredAt(5.0),
        ),
        command_id="again",
    )
    await _complete(
        store, "other", "three", delivered("a.md", second), at=6.0, title="Renamed"
    )
    return store


async def test_a_file_is_listed_once_under_its_last_title(tmp_path: Path) -> None:
    store = await _delivers(tmp_path)
    queries = ContextResultQueries(
        cast("Any", _Reads(store)), clock=lambda: OccurredAt(9.0)
    )

    listed = await queries.list(_CALL, CONTEXT)
    assert [(item.title, item.version) for item in listed.items] == [
        ("Renamed", 2),
        ("Do plan", 1),
    ]
    detail = await queries.detail(_CALL, CONTEXT, listed.items[0].result_id)
    assert [(item.title, item.version) for item in detail.versions] == [
        ("Do plan", 1),
        ("Renamed", 2),
    ]
    assert detail.submission == listed.items[0]
    with pytest.raises(LookupError, match="Submission is absent"):
        await queries.detail(_CALL, CONTEXT, MessageId("nothing"))
    await store.log.close()


async def test_an_opener_fetches_a_delivery_after_a_newer_one(tmp_path: Path) -> None:
    store = await _delivers(tmp_path)
    bodies = {"r1": b"one", "r2": b"two"}

    class Bytes:
        def read(self, resource_id: str) -> bytes:
            return bodies[resource_id]

    deliveries = ContextAgentDeliveries(
        access=cast("Any", _Child(store)),
        coordinator=ContextAdmissionCoordinator(),
        resources=lambda _context_id: Bytes(),
    )
    caller = ContextCaller(
        context_id=OPENER, run_id=None, operation_id=OperationId("call")
    )

    answer = cast(
        "Any", await deliveries.deliveries(caller, context_id=CONTEXT, arguments={})
    )
    assert [item["name"] for item in answer["items"]] == ["a.md", "b.md"]

    superseded = await store.read(
        lambda rows: next(
            row.version.ref.version_id
            for row in rows.all(RESULT_VERSION)
            if row.superseded
        )
    )
    file = await deliveries.file(
        caller,
        ContextFetchRequest(context_id=CONTEXT, delivery=f"result:{superseded}"),
        preparation=False,
    )
    assert file.content == b"one"
    with pytest.raises(LookupError, match="no such delivery"):
        await deliveries.file(
            caller,
            ContextFetchRequest(context_id=CONTEXT, delivery=str(superseded)),
            preparation=False,
        )
    await store.log.close()


async def test_only_a_marked_run_still_owes_its_results(tmp_path: Path) -> None:
    file = resource("r1", body="one")

    def version(seq: int, run: str, item: str) -> StoredResultVersion:
        name = f"{run}-{item}.md"
        return StoredResultVersion(
            seq=seq,
            version=PublishedResult(
                ref=ResultVersionRef(
                    context_id=CONTEXT,
                    result_id=MessageId(name),
                    version_id=MessageId(name),
                    version=1,
                    name=name,
                ),
                file=delivered(name, file),
                occurred_at=OccurredAt(3.0),
                run_id=RunId(run),
                title="Report",
                work_item_id=WorkItemId(item),
            ),
        )

    def ran(run: str, **fields: object) -> object:
        return queued_inference(
            run,
            origin=ContextInferenceOrigin(
                operation_id=OperationId(run),
                input_message_id=MessageId(f"{run}-input"),
                run_id=RunId(run),
            ),
            **fields,
        )

    asked = WorkDelegation(
        delegation_id=MessageId("delegation"),
        request_message_id=MessageId("request"),
        delegator_context_id=OPENER,
    )
    store = await open_context_store(
        tmp_path / "domain.db",
        file,
        cast("Any", ran("stopped", owes_results=True)),
        cast("Any", ran("told")),
        work_item("own"),
        work_item("asked", delegation=asked),
        version(0, "stopped", "own"),
        version(1, "stopped", "asked"),
        version(2, "told", "own"),
    )
    owed = await store.read(lambda rows: released_results_owed(rows, OPENER))
    assert [[item.ref.name for item in run] for run in owed] == [["stopped-own.md"]]
    await store.log.close()
