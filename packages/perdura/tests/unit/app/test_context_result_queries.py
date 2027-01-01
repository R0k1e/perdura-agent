"""A result recorded before files had versions is read from its completion."""

from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.stored_context import StoredContext
from helpers.work_rows import resource, work_item
from perdura.abi.resource_attachment import (
    ResourceLocation,
    ResourceLocationRoot,
    SubmittedResource,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.context_result_queries import (
    ContextResultQueries,
    primary_resource_id,
)
from perdura.kernel.context.rows import ContextTransaction
from perdura.kernel.context.work.models import WorkCompleted, WorkResultVersion
from perdura.kernel.context.work.records import WorkResultHead
from perdura.kernel.context.work.runtime_message import WORK_COMPLETED
from perdura.kernel.resource.errors import ResourceNotRegistered
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    PrincipalId,
    RequestId,
    ResourceId,
    WorkItemId,
)

_CALL = BoundaryCallContext(
    request_id=RequestId("read-results"),
    principal_id=PrincipalId("reader"),
    capabilities=frozenset(),
    source_plane=BoundarySourcePlane.DASHBOARD,
    trace_context=BoundaryTraceContext(),
)
_CONTENT = resource("frozen-content", body="A brief.")


async def _completes(
    store: ContextStore,
    item: str,
    *messages: str,
    resources: tuple[SubmittedResource, ...] = (),
    filenames: tuple[str, ...] = (),
    told_of: str | None = None,
) -> None:
    """A WorkItem completed by these Messages, as a store before file versions."""

    completions = tuple(
        WorkCompleted(
            work_item_id=WorkItemId(told_of or item),
            result=WorkResultVersion(
                version=version,
                goal="Publish a brief",
                done_when=("The brief exists.",),
                title="Brief",
                resources=resources
                or (
                    SubmittedResource(
                        resource_id=_CONTENT.resource_id,
                        name=filenames[version - 1] if filenames else "brief.md",
                    ),
                ),
            ),
        )
        for version, _message in enumerate(messages, start=1)
    )
    heads = tuple(
        WorkResultHead(
            version=result.version,
            message_id=MessageId(message),
            title=result.title,
            completed_at=OccurredAt(float(result.version)),
            file_count=len(result.resources),
            files=tuple(file.name for file in result.resources),
        )
        for message, completed in zip(messages, completions, strict=True)
        if (result := completed.result) is not None
    )

    def write(tx: ContextTransaction) -> None:
        tx.put(work_item(item, results=heads))
        for message, completed in zip(messages, completions, strict=True):
            assert completed.result is not None
            tx.fact(
                MessageId(message),
                WORK_COMPLETED,
                completed,
                at=OccurredAt(float(completed.result.version)),
                source=SOURCE,
            )

    await store.step(write)


def _queries(store: ContextStore) -> ContextResultQueries:
    return ContextResultQueries(StoredContext(store), clock=lambda: OccurredAt(10))


def test_the_primary_resource_is_the_first_markdown_else_plain_text_file() -> None:
    table = (ResourceId("table"), "quotes.csv", "text/csv")
    notes = (ResourceId("notes"), "notes.txt", "text/plain")
    report = (ResourceId("report"), "report.md", "text/markdown")
    assert primary_resource_id((table, notes, report)) == ResourceId("report")
    assert primary_resource_id((table, notes)) == ResourceId("notes")
    assert primary_resource_id((table,)) is None


async def test_each_version_keeps_its_filename_for_the_same_content(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db", _CONTENT)
    await _completes(
        store, "brief", "first", "second", filenames=("draft.md", "final.md")
    )
    detail = await _queries(store).detail(_CALL, CONTEXT, MessageId("second"))
    assert [
        (item.result_id, item.version, item.resources[0].name)
        for item in detail.versions
    ] == [("first", 1, "draft.md"), ("second", 2, "final.md")]
    assert {item.resources[0].resource_id for item in detail.versions} == {
        _CONTENT.resource_id
    }
    earlier = await _queries(store).detail(_CALL, CONTEXT, MessageId("first"))
    assert earlier.submission.version == 1
    assert earlier.versions == detail.versions
    await store.log.close()


async def test_the_list_shows_the_last_version_of_a_result(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db", _CONTENT)
    await _completes(store, "brief", "first", "second")
    view = await _queries(store).list(_CALL, CONTEXT)
    (item,) = view.items
    assert (item.result_id, item.version) == ("second", 2)
    assert item.primary_resource_id == _CONTENT.resource_id
    assert item.resources[0].name == "brief.md"
    assert view.observed_at == OccurredAt(10)
    await store.log.close()


async def test_no_result_is_an_answer_but_a_missing_file_is_not(
    tmp_path: Path,
) -> None:
    store = await open_context_store(tmp_path / "domain.db")
    assert (await _queries(store).list(_CALL, CONTEXT)).items == ()
    with pytest.raises(LookupError):
        await _queries(store).detail(_CALL, CONTEXT, MessageId("missing"))
    await _completes(store, "brief", "first")
    with pytest.raises(ResourceNotRegistered):
        await _queries(store).list(_CALL, CONTEXT)
    await store.log.close()


async def test_a_refused_read_is_not_an_empty_list(tmp_path: Path) -> None:
    class Denied(StoredContext):
        async def read[AnswerT](self, *asked: object) -> AnswerT:
            raise PermissionError("Read denied")

    store = await open_context_store(tmp_path / "domain.db")
    queries = ContextResultQueries(Denied(store), clock=lambda: OccurredAt(10))
    with pytest.raises(PermissionError):
        await queries.list(_CALL, CONTEXT)
    await store.log.close()


async def test_a_located_file_states_where_it_was_submitted_from(
    tmp_path: Path,
) -> None:
    loose_file = resource("elsewhere", body="Loose.")
    store = await open_context_store(tmp_path / "domain.db", _CONTENT, loose_file)
    await _completes(
        store,
        "located",
        "done",
        resources=(
            SubmittedResource(
                resource_id=_CONTENT.resource_id,
                name="report.md",
                location=ResourceLocation(
                    context_id=CONTEXT,
                    root=ResourceLocationRoot.WORKSPACE,
                    path="out/report.md",
                ),
            ),
            SubmittedResource(resource_id=loose_file.resource_id, name="loose.md"),
        ),
    )
    detail = await _queries(store).detail(_CALL, CONTEXT, MessageId("done"))
    located, loose = detail.submission.resources
    assert located.location is not None
    assert located.location.root.value == "workspace"
    assert located.location.relative_path == "out/report.md"
    assert located.location.source_context_id == CONTEXT
    assert loose.location is None
    await store.log.close()


async def test_a_fact_of_another_work_item_is_refused(tmp_path: Path) -> None:
    store = await open_context_store(tmp_path / "domain.db", _CONTENT)
    await _completes(store, "report", "done", told_of="foreign")
    with pytest.raises(ValueError, match="disagrees"):
        await _queries(store).detail(_CALL, CONTEXT, MessageId("done"))
    await store.log.close()
