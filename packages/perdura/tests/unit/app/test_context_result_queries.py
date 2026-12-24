"""Result reads use canonical immutable publication messages and resource access."""

from __future__ import annotations

from mimetypes import guess_type

import pytest
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.resource_attachment import (
    ResourceLocation,
    ResourceLocationRoot,
    SubmittedResource,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.context_result_queries import (
    ContextResultQueries,
    primary_resource_id,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkCompleted, WorkResultVersion
from perdura.kernel.context.work.records import (
    WorkItemRecord,
    WorkResultHead,
    WorkState,
)
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    canonical_resource_locator,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    PrincipalId,
    RequestId,
    ResourceId,
    RuntimeComponentId,
    WorkItemId,
)


class ReadPort:
    def __init__(self) -> None:
        self.context_id = ContextId("research")
        self.principal = PrincipalId("reader")
        self.call = BoundaryCallContext(
            request_id=RequestId("read-results"),
            principal_id=self.principal,
            capabilities=frozenset(),
            source_plane=BoundarySourcePlane.DASHBOARD,
            trace_context=BoundaryTraceContext(),
        )
        self.messages: dict[MessageId, Message] = {}
        self.work = WorkState()
        self.media_types: dict[ResourceId, str] = {}
        self.denied = False
        self.missing_resource = False

    def append(
        self,
        ident: str,
        text: str,
        replaces: str | None = None,
        *,
        filename: str = "brief.md",
        resources: tuple[SubmittedResource, ...] | None = None,
    ) -> MessageId:
        message_id = MessageId(ident)
        previous = self.messages[MessageId(replaces)].data if replaces else None
        item_id = (
            previous.work_item_id
            if isinstance(previous, WorkCompleted)
            else WorkItemId(ident)
        )
        item = self.work.get(item_id)
        payload = WorkCompleted(
            work_item_id=item_id,
            result=WorkResultVersion(
                version=len(item.results) + 1 if item else 1,
                goal="Publish a brief",
                done_when=("The brief exists.",),
                title="Brief",
                resources=resources
                or (
                    SubmittedResource(
                        resource_id=ResourceId("frozen-content"), name=filename
                    ),
                ),
            ),
        )
        if payload.result is None:
            raise ValueError("Test completion requires files")
        for resource in payload.result.resources:
            self.media_types[resource.resource_id] = (
                guess_type(resource.name)[0] or "application/octet-stream"
            )
        head = WorkResultHead(
            version=payload.result.version,
            message_id=message_id,
            title=payload.result.title,
            completed_at=OccurredAt(len(self.messages) + 1),
            file_count=len(payload.result.resources),
            files=tuple(resource.name for resource in payload.result.resources),
        )
        updated = (
            item
            or WorkItemRecord(
                work_item_id=item_id, context_id=self.context_id, goal="Publish a brief"
            )
        ).model_copy(update={"results": (*(item.results if item else ()), head)})
        self.work = WorkState(
            items=(
                *(entry for entry in self.work.items if entry.work_item_id != item_id),
                updated,
            )
        )
        self.messages[message_id] = Message(
            meta=MessageMeta(
                id=message_id,
                name=parse_message_name("work.completed"),
                source=RuntimeMessageSource(
                    kind=MessageSourceKind.RUNTIME,
                    content_authority=MessageAuthority.RUNTIME,
                    component_id=RuntimeComponentId("context"),
                ),
                at=OccurredAt(len(self.messages) + 1),
            ),
            data=payload,
        )
        return message_id

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        if self.denied:
            raise PermissionError("Read denied")
        assert context_id == self.context_id
        assert call is self.call
        return ContextState(
            log_position=LogPosition(len(self.messages)),
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Research",
                instructions="Read",
            ),
            work=self.work,
        )

    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> Message:
        assert context_id == self.context_id
        assert call is self.call
        return self.messages[message_id]

    async def resource(
        self, call: BoundaryCallContext, context_id: ContextId, resource_id: ResourceId
    ) -> ResourceRecord:
        assert context_id == self.context_id
        assert call is self.call
        if self.missing_resource:
            raise FileNotFoundError(resource_id)
        digest = ResourceDigest("a" * 64)
        return ResourceRecord(
            resource_id=resource_id,
            digest=digest,
            size=ByteCount(12),
            media_type=MediaType(self.media_types.get(resource_id, "text/markdown")),
            locator=canonical_resource_locator(digest),
        )


def queries(port: ReadPort) -> ContextResultQueries:
    return ContextResultQueries(port, clock=lambda: OccurredAt(10))


def test_the_primary_resource_is_the_first_markdown_else_plain_text_file() -> None:
    table = (ResourceId("table"), "quotes.csv", "text/csv")
    notes = (ResourceId("notes"), "notes.txt", "text/plain")
    report = (ResourceId("report"), "report.md", "text/markdown")
    assert primary_resource_id((table, notes, report)) == ResourceId("report")
    assert primary_resource_id((table, notes)) == ResourceId("notes")
    assert primary_resource_id((table,)) is None


@pytest.mark.asyncio
async def test_each_version_retains_its_submitted_filename_for_the_same_content() -> (
    None
):
    port = ReadPort()
    first = port.append("first", "First", filename="draft.md")
    second = port.append("second", "Second", "first", filename="final.md")
    detail = await queries(port).detail(port.call, port.context_id, second)
    assert tuple(version.resources[0].name for version in detail.versions) == (
        "draft.md",
        "final.md",
    )
    assert tuple(version.result_id for version in detail.versions) == (
        first,
        second,
    )
    assert len({version.resources[0].resource_id for version in detail.versions}) == 1


@pytest.mark.asyncio
async def test_current_result_heads_come_from_messages_not_run_returns() -> None:
    port = ReadPort()
    port.append("first", "First version")
    second = port.append("second", "Second version", "first")
    view = await queries(port).list(port.call, port.context_id)
    assert tuple(item.result_id for item in view.items) == (second,)
    assert view.items[0].version == 2
    assert view.items[0].primary_resource_id == ResourceId("frozen-content")
    assert view.items[0].resources[0].name == "brief.md"
    assert view.observed_at == OccurredAt(10)


@pytest.mark.asyncio
async def test_historical_version_stays_immutable_and_chain_is_explicit() -> None:
    port = ReadPort()
    port.append("first", "First version")
    port.append("second", "Second version", "first")
    view = await queries(port).detail(port.call, port.context_id, MessageId("first"))
    assert view.submission.version == 1
    assert view.submission.primary_resource_id == ResourceId("frozen-content")
    assert tuple(item.version for item in view.versions) == (1, 2)


@pytest.mark.asyncio
async def test_empty_results_are_success_but_denied_or_missing_data_fail() -> None:
    port = ReadPort()
    assert (await queries(port).list(port.call, port.context_id)).items == ()
    port.denied = True
    with pytest.raises(PermissionError):
        await queries(port).list(port.call, port.context_id)
    port.denied = False
    port.append("first", "Content")
    port.missing_resource = True
    with pytest.raises(FileNotFoundError):
        await queries(port).list(port.call, port.context_id)


@pytest.mark.asyncio
async def test_unknown_submission_is_absent_not_an_empty_detail() -> None:
    port = ReadPort()
    with pytest.raises(LookupError):
        await queries(port).detail(port.call, port.context_id, MessageId("missing"))


@pytest.mark.asyncio
async def test_a_located_resource_states_where_it_was_submitted_from() -> None:
    port = ReadPort()
    message_id = port.append(
        "located",
        "Body",
        resources=(
            SubmittedResource(
                resource_id=ResourceId("frozen-content"),
                name="report.md",
                location=ResourceLocation(
                    context_id=port.context_id,
                    root=ResourceLocationRoot.WORKSPACE,
                    path="out/report.md",
                ),
            ),
            SubmittedResource(resource_id=ResourceId("elsewhere"), name="loose.md"),
        ),
    )
    detail = await queries(port).detail(port.call, port.context_id, message_id)
    located, loose = detail.submission.resources
    assert located.location is not None
    assert located.location.root.value == "workspace"
    assert located.location.relative_path == "out/report.md"
    assert located.location.source_context_id == port.context_id
    assert loose.location is None


@pytest.mark.asyncio
async def test_result_read_refuses_a_fact_from_another_work_item() -> None:
    port = ReadPort()
    identity = port.append("report", "Report")
    message = port.messages[identity]
    payload = message.data
    assert isinstance(payload, WorkCompleted)
    port.messages[identity] = message.model_copy(
        update={
            "data": payload.model_copy(update={"work_item_id": WorkItemId("foreign")})
        }
    )
    with pytest.raises(ValueError):
        await queries(port).detail(port.call, port.context_id, identity)
