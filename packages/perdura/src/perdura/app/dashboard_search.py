"""Operator search over what the Dashboard shows, read from the rows of each Context."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Protocol

from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    boundary_result_passthrough,
)
from perdura.app.channel_views import sender_identity
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.dashboard_search_text import excerpt, match_start, rendered_text
from perdura.app.file_use_cases import ContextFileSearch
from perdura.contracts.dashboard.contexts import DashboardContextWorkPhase
from perdura.contracts.dashboard.search import (
    DashboardFileSearchHit,
    DashboardMessageSearchHit,
    DashboardSearchSender,
    DashboardSearchUnavailableContext,
    DashboardSearchView,
    DashboardWorkItemSearchHit,
    DashboardWorkspaceSearchHit,
)
from perdura.contracts.public.filesystem.root import FilesystemRoot
from perdura.kernel.communication.channel_reads import shown_channels
from perdura.kernel.communication.channel_rows import endpoint_row
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.display_title import context_display_title
from perdura.kernel.context.models import ContextMetadata
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    INFERENCE,
    MESSAGE,
    WORK_ITEM,
    active_inference,
    latest,
)
from perdura.kernel.context.work.publications import PublishedResult
from perdura.kernel.context.work.records import WorkItemRecord
from perdura.kernel.context.work.result_rows import current_results
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.rows import RowPage
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
)
from returns.result import Failure, Result, Success

# Directory entries one search may examine across every Context's roots.
FILE_CANDIDATE_LIMIT = 1000
# Messages one question to a Context reads before others may ask.
_MESSAGE_PAGE = 500
_LAYER_ORDER = {AgentRole.PERSONAL: 0, AgentRole.WORKSPACE: 1}


class DashboardSearchReadPort(Protocol):
    async def directory(self, call: BoundaryCallContext) -> ContextDirectory: ...
    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT: ...
    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None: ...
    async def files(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        query: str,
        *,
        exclude: frozenset[Path],
        limit: int,
        candidate_limit: int,
    ) -> Result[ContextFileSearch, BoundaryError]: ...


class DashboardSearchApplicationService(Protocol):
    async def search(
        self, call: BoundaryCallContext, query: str, *, limit: int = 50
    ) -> Result[DashboardSearchView, BoundaryError]: ...


@dataclass(frozen=True)
class _Delivery:
    owner: ContextId
    result_id: MessageId
    at: OccurredAt
    name: str
    root: FilesystemRoot | None
    path: str


@dataclass(frozen=True)
class _Found:
    """What one Context holds that a search names, but its Messages."""

    record: ContextMetadata
    title: str
    items: tuple[WorkItemRecord, ...]
    # When it last changed Work, ran or exchanged a Message.
    active_at: OccurredAt | None
    delivered: Mapping[str, _Delivery]
    shown: frozenset[ChannelId]


@dataclass(frozen=True)
class _Owner:
    found: _Found
    workspace: ContextId | None

    @property
    def title(self) -> str:
        return self.found.title


class _Dated(Protocol):
    @property
    def at(self) -> OccurredAt | None: ...


def _newest[Hit: _Dated](hits: Iterable[Hit]) -> list[Hit]:
    # A hit without a recorded time follows every dated one.
    return sorted(
        hits, key=lambda hit: -1.0 if hit.at is None else hit.at, reverse=True
    )


def _contains(text: str, needle: str) -> bool:
    return match_start(text, needle) is not None


def _may_contain(raw: str, needle: str) -> bool:
    # Rendering only removes markup, so every word of a rendered match is
    # already in the source text; most messages are excluded before rendering.
    folded = raw.casefold()
    return all(word in folded for word in needle.casefold().split())


def _modified_at(value: str | None) -> OccurredAt | None:
    return (
        None if value is None else OccurredAt(datetime.fromisoformat(value).timestamp())
    )


def _workspace_of(
    context_id: ContextId, entries: Mapping[ContextId, ContextDirectoryEntry]
) -> ContextId | None:
    current: ContextId | None = context_id
    while current is not None:
        entry = entries.get(current)
        if entry is None or entry.intent.layer is AgentRole.PERSONAL:
            return None
        if entry.intent.layer is AgentRole.WORKSPACE:
            return current
        current = entry.intent.parent_context_id
    return None


def _workspace_title(
    owners: Mapping[ContextId, _Owner], context_id: ContextId
) -> str | None:
    workspace = owners[context_id].workspace
    owner = None if workspace is None else owners.get(workspace)
    return None if owner is None else owner.title


def _found(rows: ContextRows) -> _Found:
    items = rows.all(WORK_ITEM)
    running, ended = active_inference(rows), rows.greatest(INFERENCE, "settled")
    said = latest(rows, MESSAGE)
    return _Found(
        record=rows.context,
        title=context_display_title(rows.context),
        items=items,
        active_at=max(
            (
                at
                for at in (
                    *(item.clock.updated_at for item in items),
                    None if running is None else running.admitted_at,
                    None
                    if ended is None or ended.lifecycle is None
                    else ended.lifecycle.settled_at,
                    None if said is None else said.occurred_at,
                )
                if at is not None
            ),
            default=None,
        ),
        delivered={
            row.version.file.path: _delivery(rows.context.context_id, row.version)
            for row in current_results(rows)
        },
        shown=shown_channels(rows),
    )


def _delivery(owner: ContextId, version: PublishedResult) -> _Delivery:
    location = version.file.resource.location
    return _Delivery(
        owner=owner,
        result_id=version.ref.result_id,
        at=version.occurred_at,
        name=version.file.resource.name,
        root=None if location is None else FilesystemRoot(location.root),
        path=version.file.resource.name if location is None else location.path,
    )


def _message_hits(
    rows: ContextRows, *, channel_id: ChannelId, after: int | None, needle: str
) -> tuple[int | None, tuple[DashboardMessageSearchHit, ...]]:
    """The hits in one page of a Channel, and where the next page starts."""

    page = rows.page(
        MESSAGE,
        RowPage(lookup=("channel", str(channel_id)), after=after, limit=_MESSAGE_PAGE),
    )
    return page[-1][0] if len(page) == _MESSAGE_PAGE else None, tuple(
        hit
        for _, message in page
        if (hit := _message_hit(rows, message, needle)) is not None
    )


def _message_hit(
    rows: ContextRows, message: PostedCommunicationMessage, needle: str
) -> DashboardMessageSearchHit | None:
    content = message.content
    if not isinstance(content, TextMessageContent) or not _may_contain(
        content.text, needle
    ):
        return None
    endpoint = endpoint_row(rows, message.sender_endpoint_id).endpoint
    sender = endpoint.descriptor
    is_agent = isinstance(sender, ContextEndpointDescriptor)
    # Another Agent writing here is delegation, not the person's conversation
    # with this Context's Agent.
    if is_agent and sender.context_id != rows.context.context_id:
        return None
    text = rendered_text(content.text)
    if not _contains(text, needle):
        return None
    identity = sender_identity(endpoint)
    title = context_display_title(rows.context)
    return DashboardMessageSearchHit(
        context_id=rows.context.context_id,
        at=message.occurred_at,
        channel_id=message.channel_id,
        message_id=message.message_id,
        excerpt=excerpt(text, needle),
        sender=DashboardSearchSender.PERSON
        if identity.is_operator
        else DashboardSearchSender.AGENT
        if is_agent
        else DashboardSearchSender.OTHER,
        sender_name=title if is_agent else identity.display_name,
        conversation_title=None if rows.context.layer is AgentRole.PERSONAL else title,
    )


class DashboardSearchUseCases:
    def __init__(self, port: DashboardSearchReadPort) -> None:
        self._port = port

    async def search(
        self, call: BoundaryCallContext, query: str, *, limit: int = 50
    ) -> Result[DashboardSearchView, BoundaryError]:
        async def read() -> Result[DashboardSearchView, BoundaryError]:
            needle = query.strip()
            if not needle or limit < 1:
                raise ValueError("Search requires a query and positive limit")
            directory = await self._port.directory(call)
            entries = {entry.intent.context_id: entry for entry in directory.entries}
            owners: dict[ContextId, _Owner] = {}
            unavailable: list[DashboardSearchUnavailableContext] = []
            for entry in sorted(
                directory.entries,
                key=lambda entry: _LAYER_ORDER.get(entry.intent.layer, 2),
            ):
                context_id = entry.intent.context_id
                if entry.phase is ContextProvisioningPhase.DELETING:
                    continue
                if entry.phase is not ContextProvisioningPhase.READY:
                    # Still being created: nothing failed, it is not there yet.
                    unavailable.append(
                        DashboardSearchUnavailableContext(
                            context_id=context_id,
                            title=entry.intent.title,
                            opening=True,
                            unavailable_context_id=None,
                            cause=None,
                            failure=None,
                            plugins=(),
                        )
                    )
                    continue
                try:
                    found = await self._port.read(call, context_id, _found)
                except ContextRuntimeUnavailableError as error:
                    unavailable.append(await self._unavailable(call, context_id, error))
                    continue
                if found.record.context_id != context_id:
                    raise ValueError("Search read returned another Context's rows")
                owners[context_id] = _Owner(found, _workspace_of(context_id, entries))
            messages = await self._messages(call, owners, needle)
            files = await self._files(call, owners, needle, limit)
            if isinstance(files, Failure):
                return Failure(files.failure())
            file_hits, files_incomplete = files.unwrap()
            groups = (
                _newest(self._workspaces(owners, needle)),
                _newest(self._work_items(owners, needle)),
                _newest(messages),
                _newest(file_hits),
            )
            workspaces, work_items, found_messages, found_files = groups
            return Success(
                DashboardSearchView(
                    query=needle,
                    workspaces=tuple(workspaces[:limit]),
                    work_items=tuple(work_items[:limit]),
                    messages=tuple(found_messages[:limit]),
                    files=tuple(found_files[:limit]),
                    unavailable=tuple(unavailable),
                    truncated=any(len(group) > limit for group in groups),
                    incomplete=files_incomplete or bool(unavailable),
                )
            )

        return await boundary_result_passthrough(read)

    async def _unavailable(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        error: ContextRuntimeUnavailableError,
    ) -> DashboardSearchUnavailableContext:
        """Everything known about why search could not read this Context."""

        cause, failure, plugins = error.seen_from(context_id)
        return DashboardSearchUnavailableContext(
            context_id=context_id,
            title=await self._port.stored_title(call, context_id),
            opening=False,
            unavailable_context_id=error.context_id,
            cause=cause,
            failure=failure,
            plugins=plugins,
        )

    @staticmethod
    def _workspaces(
        owners: Mapping[ContextId, _Owner], needle: str
    ) -> Iterable[DashboardWorkspaceSearchHit]:
        # A workspace was last active when any Context of its subtree was.
        latest_at: dict[ContextId, OccurredAt] = {}
        for owner in owners.values():
            at = owner.found.active_at
            if owner.workspace is not None and at is not None:
                latest_at[owner.workspace] = max(at, latest_at.get(owner.workspace, at))
        for context_id, owner in owners.items():
            if owner.found.record.layer is not AgentRole.WORKSPACE:
                continue
            instructions = rendered_text(owner.found.record.instructions)
            if not (_contains(owner.title, needle) or _contains(instructions, needle)):
                continue
            yield DashboardWorkspaceSearchHit(
                context_id=context_id,
                at=latest_at.get(context_id),
                title=owner.title,
                instructions=None
                if owner.found.record.title is None and _contains(owner.title, needle)
                else excerpt(instructions, needle),
                work_item_count=sum(
                    len(other.found.items)
                    for other in owners.values()
                    if other.workspace == context_id
                ),
            )

    @staticmethod
    def _work_items(
        owners: Mapping[ContextId, _Owner], needle: str
    ) -> Iterable[DashboardWorkItemSearchHit]:
        for context_id, owner in owners.items():
            for item in owner.found.items:
                title = rendered_text(item.goal)
                if not _contains(title, needle):
                    continue
                yield DashboardWorkItemSearchHit(
                    context_id=context_id,
                    at=item.clock.updated_at,
                    work_item_id=item.work_item_id,
                    title=excerpt(title, needle),
                    phase=DashboardContextWorkPhase(item.phase.value),
                    workspace_title=_workspace_title(owners, context_id),
                )

    async def _messages(
        self,
        call: BoundaryCallContext,
        owners: Mapping[ContextId, _Owner],
        needle: str,
    ) -> Iterable[DashboardMessageSearchHit]:
        """The texts that contain the needle in the Channels a Dashboard shows."""

        # A message is one result however many Contexts hold its Channel.
        hits: dict[tuple[ChannelId, MessageId], DashboardMessageSearchHit] = {}
        for context_id, owner in owners.items():
            for channel_id in owner.found.shown:
                after: int | None = None
                while True:
                    after, found = await self._port.read(
                        call,
                        context_id,
                        partial(
                            _message_hits,
                            channel_id=channel_id,
                            after=after,
                            needle=needle,
                        ),
                    )
                    for hit in found:
                        hits.setdefault((hit.channel_id, hit.message_id), hit)
                    if after is None:
                        break
        return hits.values()

    async def _files(
        self,
        call: BoundaryCallContext,
        owners: Mapping[ContextId, _Owner],
        needle: str,
        limit: int,
    ) -> Result[tuple[list[DashboardFileSearchHit], bool], BoundaryError]:
        delivered = {
            path: delivery
            for owner in owners.values()
            for path, delivery in owner.found.delivered.items()
        }
        hits: dict[str, DashboardFileSearchHit] = {}
        searched: set[Path] = set()
        budget = FILE_CANDIDATE_LIMIT
        incomplete = False
        for context_id in owners:
            if budget == 0:
                incomplete = True
                break
            result = await self._port.files(
                call,
                context_id,
                needle,
                exclude=frozenset(searched),
                limit=limit + 1,
                candidate_limit=budget,
            )
            if isinstance(result, Failure):
                return Failure(result.failure())
            page = result.unwrap()
            searched.update(page.directories)
            budget = max(0, budget - page.examined)
            incomplete = incomplete or page.incomplete
            for match in page.matches:
                actual = str(match.actual_path)
                delivery = delivered.get(actual)
                hits[actual] = DashboardFileSearchHit(
                    context_id=context_id,
                    at=_modified_at(match.node.modified_at),
                    name=match.node.name,
                    root=match.root,
                    path=match.node.path,
                    workspace_title=_workspace_title(owners, context_id),
                    delivered_result_id=None
                    if delivery is None
                    else delivery.result_id,
                )
        for actual, delivery in delivered.items():
            if actual in hits or not (
                _contains(delivery.name, needle) or _contains(delivery.path, needle)
            ):
                continue
            hits[actual] = DashboardFileSearchHit(
                context_id=delivery.owner,
                at=delivery.at,
                name=delivery.name,
                root=delivery.root,
                path=delivery.path,
                workspace_title=_workspace_title(owners, delivery.owner),
                delivered_result_id=delivery.result_id,
            )
        return Success((list(hits.values()), incomplete))
