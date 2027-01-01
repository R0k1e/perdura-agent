"""Read immutable Context publications through existing authorized state/log ports."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import NamedTuple

from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_row_reads import OperatorRowReads
from perdura.contracts.dashboard.contexts import (
    DashboardContextResourceRefView,
    DashboardContextResultDetailView,
    DashboardContextResultListView,
    DashboardContextResultView,
)
from perdura.contracts.dashboard.filesystem import DashboardRecordedFileLocation
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.contracts.public.filesystem.root import FilesystemRoot
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import WORK_ITEM
from perdura.kernel.context.work.models import WorkCompleted
from perdura.kernel.context.work.publications import (
    PublishedResult,
    StoredResultVersion,
)
from perdura.kernel.context.work.records import WorkResultHead
from perdura.kernel.context.work.result_rows import (
    current_results,
    result_series,
    result_version,
)
from perdura.kernel.context.work.results import result_from_completion
from perdura.kernel.resource.context_rows import registered_resource
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    LogPosition,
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


class DeliveredResults(NamedTuple):
    """What a Context's work delivered, at one position."""

    position: LogPosition
    items: tuple[DashboardContextResultView, ...]


def delivered_results(rows: ContextRows) -> DeliveredResults:
    """The current version of each delivered file, and each recorded result."""

    return DeliveredResults(
        rows.position,
        (
            *_files(rows, current_results(rows)),
            *(
                _recorded(rows, item.work_item_id, item.results[-1])
                for item in rows.where(WORK_ITEM, "result", "1")
            ),
        ),
    )


def _result_versions(rows: ContextRows, result_id: MessageId) -> DeliveredResults:
    """Every version of the result that this id names one of."""

    named = result_version(rows, result_id)
    if named is not None:
        series = result_series(rows, named.version.ref.result_id)
        return DeliveredResults(rows.position, _files(rows, series))
    return DeliveredResults(
        rows.position,
        next(
            (
                tuple(_recorded(rows, item.work_item_id, head) for head in item.results)
                for item in rows.where(WORK_ITEM, "result", "1")
                if any(head.message_id == result_id for head in item.results)
            ),
            (),
        ),
    )


def _files(
    rows: ContextRows, versions: tuple[StoredResultVersion, ...]
) -> tuple[DashboardContextResultView, ...]:
    """Each version under the title it was last delivered by."""

    return tuple(
        published_result_view(
            row.version,
            registered_resource(rows, row.version.file.resource.resource_id).media_type,
            title=row.attribution.title,
            work_item_id=row.attribution.work_item_id,
        )
        for row in versions
    )


def _recorded(
    rows: ContextRows, work_item_id: WorkItemId, head: WorkResultHead
) -> DashboardContextResultView:
    """A result recorded before files had versions, by the fact that recorded it."""

    found = rows.facts.message(head.message_id)
    if found is None:
        raise LookupError(f"The log holds no result under {head.message_id!r}")
    message = found[2]
    result = result_from_completion(message, work_item_id=work_item_id, head=head)
    if not isinstance(message.data, WorkCompleted):
        raise ValueError("Result requires a completion")
    return recorded_result_view(
        context_id=rows.context.context_id,
        message_id=message.meta.id,
        committed_at=message.meta.at,
        payload=message.data,
        media_types={
            item.resource_id: registered_resource(rows, item.resource_id).media_type
            for item in result.resources
        },
    )


class ContextResultQueries:
    def __init__(
        self,
        port: OperatorRowReads,
        *,
        clock: Callable[[], OccurredAt],
    ) -> None:
        self._port = port
        self._clock = clock

    async def list(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardContextResultListView:
        delivered = await self._port.read(call, context_id, delivered_results)
        return DashboardContextResultListView(
            context_id=context_id,
            cursor=encode_message_log_cursor(delivered.position),
            observed_at=self._clock(),
            items=tuple(
                sorted(
                    delivered.items, key=lambda item: item.committed_at, reverse=True
                )
            ),
        )

    async def detail(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        result_id: MessageId,
    ) -> DashboardContextResultDetailView:
        found = await self._port.read(
            call, context_id, lambda rows: _result_versions(rows, result_id)
        )
        submission = next(
            (version for version in found.items if version.result_id == result_id), None
        )
        if submission is None:
            raise LookupError(
                f"Submission is absent from Context {context_id}: {result_id}"
            )
        return DashboardContextResultDetailView(
            context_id=context_id,
            cursor=encode_message_log_cursor(found.position),
            observed_at=self._clock(),
            submission=submission,
            versions=found.items,
        )
