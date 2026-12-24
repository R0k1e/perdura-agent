"""Read immutable Context publications through existing authorized state/log ports."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Protocol

from anyio import to_thread
from anyio.lowlevel import checkpoint
from perdura.abi.notice.message import Message
from perdura.app.application_boundary import BoundaryCallContext
from perdura.contracts.dashboard.contexts import (
    DashboardContextResourceRefView,
    DashboardContextResultDetailView,
    DashboardContextResultListView,
    DashboardContextResultView,
)
from perdura.contracts.dashboard.filesystem import DashboardRecordedFileLocation
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.contracts.public.filesystem.root import FilesystemRoot
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkCompleted
from perdura.kernel.context.work.publications import PublishedResult
from perdura.kernel.context.work.records import WorkResultHead
from perdura.kernel.context.work.result_reads import work_results
from perdura.kernel.context.work.results import result_from_completion
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    ResourceId,
    WorkItemId,
)

_MARKDOWN_SUFFIXES = (".md", ".markdown")


def recorded_result_view(
    *,
    context_id: ContextId,
    message_id: MessageId,
    committed_at: OccurredAt,
    payload: WorkCompleted,
    media_types: Mapping[ResourceId, str | None],
) -> DashboardContextResultView:
    """One immutable result version from the completion that committed it.

    Media types come from records the caller already authorized. A missing
    record keeps the submitted name and leaves the type unknown.
    """

    result = payload.result
    if result is None:
        raise ValueError("Completion has no result")
    resources: list[DashboardContextResourceRefView] = []
    records: list[tuple[ResourceId, str, str]] = []
    for attachment in result.resources:
        media_type = media_types.get(attachment.resource_id)
        records.append((attachment.resource_id, attachment.name, media_type or ""))
        resources.append(
            DashboardContextResourceRefView(
                resource_id=attachment.resource_id,
                name=attachment.name,
                media_type=media_type,
                location=None
                if attachment.location is None
                else DashboardRecordedFileLocation(
                    root=FilesystemRoot(attachment.location.root.value),
                    relative_path=attachment.location.path,
                    source_context_id=attachment.location.context_id,
                ),
            )
        )
    return DashboardContextResultView(
        context_id=context_id,
        result_id=message_id,
        source_context_id=context_id if payload.run_id is not None else None,
        source_inference_id=None
        if payload.run_id is None
        else InferenceAddress(str(payload.run_id)),
        title=result.title,
        resources=tuple(resources),
        primary_resource_id=primary_resource_id(tuple(records)),
        work_item_id=payload.work_item_id,
        version=result.version,
        committed_at=committed_at,
    )


def published_result_view(
    version: PublishedResult,
    media_type: str | None,
    *,
    title: str | None,
    work_item_id: WorkItemId | None,
) -> DashboardContextResultView:
    ref = version.ref
    attachment = version.file.resource
    location = attachment.location
    return DashboardContextResultView(
        context_id=ref.context_id,
        source_context_id=ref.context_id,
        source_inference_id=None
        if version.run_id is None
        else InferenceAddress(str(version.run_id)),
        result_id=ref.version_id,
        series_id=ref.result_id,
        version=ref.version,
        title=title or ref.name,
        work_item_id=work_item_id,
        resources=(
            DashboardContextResourceRefView(
                resource_id=attachment.resource_id,
                name=ref.name,
                media_type=media_type,
                location=None
                if location is None
                else DashboardRecordedFileLocation(
                    root=FilesystemRoot(location.root.value),
                    relative_path=location.path,
                    source_context_id=location.context_id,
                ),
            ),
        ),
        primary_resource_id=primary_resource_id(
            ((attachment.resource_id, ref.name, media_type or ""),)
        ),
        committed_at=version.occurred_at,
    )


def primary_resource_id(
    resources: tuple[tuple[ResourceId, str, str], ...],
) -> ResourceId | None:
    """A result's body: its first Markdown file, else its first plain-text file."""

    for media_type, suffixes in (
        ("text/markdown", _MARKDOWN_SUFFIXES),
        ("text/plain", (".txt",)),
    ):
        for resource_id, name, recorded in resources:
            if recorded.split(";")[0].strip() == media_type or (
                name.casefold().endswith(suffixes)
            ):
                return resource_id
    return None


class ContextResultReadPort(Protocol):
    """Every read checks the principal at the existing owner/resource boundary."""

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...

    async def message(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        message_id: MessageId,
    ) -> Message: ...

    async def resource(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        resource_id: ResourceId,
    ) -> ResourceRecord: ...


class ContextResultQueries:
    def __init__(
        self,
        port: ContextResultReadPort,
        *,
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._port = port
        self._clock = clock

    async def list(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardContextResultListView:
        state = await self._snapshot(call, context_id)
        return await self.list_snapshot(call, state)

    async def list_snapshot(
        self, call: BoundaryCallContext, state: ContextState
    ) -> DashboardContextResultListView:
        """Read heads at an already authorized snapshot's exact cursor."""
        context_id = state.record.context_id
        items: list[DashboardContextResultView] = []
        heads = await to_thread.run_sync(latest_result_heads, state)
        for item_id, head in reversed(heads):
            await checkpoint()
            message, payload = await self._read(call, context_id, item_id, head)
            items.append(await self._project(context_id, message, payload, call))
        for version in await to_thread.run_sync(work_results(state).current):
            items.append(await self._published(call, state, version))
        items.sort(key=lambda item: item.committed_at, reverse=True)
        return DashboardContextResultListView(
            context_id=context_id,
            cursor=encode_message_log_cursor(state.log_position),
            observed_at=self._clock(),
            items=tuple(items),
        )

    async def detail(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        result_id: MessageId,
    ) -> DashboardContextResultDetailView:
        state = await self._snapshot(call, context_id)
        published = work_results(state).versions()
        selected = next(
            (item for item in published if item.ref.version_id == result_id), None
        )
        if selected is not None:
            history = tuple(
                item
                for item in published
                if item.ref.result_id == selected.ref.result_id
            )
            versions = tuple(
                [
                    await self._published(
                        call, state, item, current=item == history[-1]
                    )
                    for item in history
                ]
            )
            return DashboardContextResultDetailView(
                context_id=context_id,
                cursor=encode_message_log_cursor(state.log_position),
                observed_at=self._clock(),
                submission=next(
                    item for item in versions if item.result_id == result_id
                ),
                versions=versions,
            )
        for item in state.work.items:
            if not any(head.message_id == result_id for head in item.results):
                continue
            versions = tuple(
                [
                    await self._project(
                        context_id,
                        *(await self._read(call, context_id, item.work_item_id, head)),
                        call,
                    )
                    for head in item.results
                ]
            )
            selected = next(
                version for version in versions if version.result_id == result_id
            )
            return DashboardContextResultDetailView(
                context_id=context_id,
                cursor=encode_message_log_cursor(state.log_position),
                observed_at=self._clock(),
                submission=selected,
                versions=versions,
            )
        raise LookupError(
            f"Submission is absent from Context {context_id}: {result_id}"
        )

    async def _published(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        version: PublishedResult,
        *,
        current: bool = True,
    ) -> DashboardContextResultView:
        await checkpoint()
        ref = version.ref
        attachment = version.file.resource
        resource = await self._port.resource(
            call, ref.context_id, attachment.resource_id
        )
        completion = work_results(state).latest_publication(
            ref.result_id, version_id=None if current else ref.version_id
        )
        return published_result_view(
            version,
            resource.media_type,
            title=completion.title if completion else version.title,
            work_item_id=completion.work_item_id
            if completion
            else version.work_item_id,
        )

    async def _snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        state = await self._port.snapshot(call, context_id)
        if state.record.context_id != context_id:
            raise ValueError("Result read returned another Context's state")
        return state

    async def _read(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        work_item_id: WorkItemId,
        head: WorkResultHead,
    ) -> tuple[Message, WorkCompleted]:
        message = await self._port.message(call, context_id, head.message_id)
        if message.meta.id != head.message_id:
            raise ValueError("Result read returned another Message identity")
        result_from_completion(message, work_item_id=work_item_id, head=head)
        if not isinstance(message.data, WorkCompleted):
            raise ValueError("Result requires a completion")
        return message, message.data

    async def _project(
        self,
        context_id: ContextId,
        message: Message,
        payload: WorkCompleted,
        call: BoundaryCallContext,
    ) -> DashboardContextResultView:
        if payload.result is None:
            raise ValueError("Completion has no result")
        media_types: dict[ResourceId, str | None] = {}
        for attachment in payload.result.resources:
            resource = await self._port.resource(
                call, context_id, attachment.resource_id
            )
            if resource.resource_id != attachment.resource_id:
                raise ValueError("Resource read returned another immutable identity")
            media_types[resource.resource_id] = resource.media_type
        return recorded_result_view(
            context_id=context_id,
            message_id=message.meta.id,
            committed_at=message.meta.at,
            payload=payload,
            media_types=media_types,
        )


def latest_result_heads(
    state: ContextState,
) -> tuple[tuple[WorkItemId, WorkResultHead], ...]:
    return tuple(
        sorted(
            (
                (item.work_item_id, item.results[-1])
                for item in state.work.items
                if item.results
            ),
            key=lambda entry: entry[1].completed_at,
        )
    )
