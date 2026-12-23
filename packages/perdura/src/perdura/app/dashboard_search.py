"""Operator search over what the Dashboard shows, read from current state."""

from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    boundary_result_passthrough,
)
from perdura.app.channel_use_cases import endpoint_identity, reader_channel_ids
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.dashboard_search_text import excerpt, match_start, rendered_text
from perdura.app.file_use_cases import ContextFileSearch
from perdura.app.receipt_work_history import ReceiptWorkHistory
from perdura.app.stored_message_views import stored_messages_source, stored_pages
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
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.stored_messages import StoredMessageReads
from perdura.kernel.context.display_title import context_display_title
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.result_reads import work_results
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningPhase,
)
from perdura.kernel.legacy import runs as legacy_runs
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    WorkItemId,
)
from returns.result import Failure, Result, Success

# Directory entries one search may examine across every Context's roots.
FILE_CANDIDATE_LIMIT = 1000
_LAYER_ORDER = {AgentRole.PERSONAL: 0, AgentRole.WORKSPACE: 1}


class DashboardSearchReadPort(Protocol):
    async def directory(self, call: BoundaryCallContext) -> ContextDirectory: ...
    async def current(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...
    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState: ...
    async def read_receipt_work(
        self, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptWorkHistory | None: ...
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
class _Owner:
    state: ContextState
    title: str
    workspace: ContextId | None
    updated: Mapping[WorkItemId, OccurredAt]
    # Paged reads of the Messages a current view does not hold.
    reads: StoredMessageReads | None = None


@dataclass(frozen=True)
class _Delivery:
    owner: ContextId
    result_id: MessageId
    at: OccurredAt
    name: str
    root: FilesystemRoot | None
    path: str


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


async def _shown_messages(
    owner: _Owner, shown: frozenset[ChannelId]
) -> AsyncIterator[PostedCommunicationMessage]:
    if owner.reads is None:
        for message in owner.state.communication.all_messages():
            yield message
        return
    async for stored in stored_pages(owner.reads, channel_ids=shown):
        yield stored.message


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
                    state = await self._port.current(call, context_id)
                    reads = None
                    if not state.communication.is_complete:
                        # The message search pages a current view's Messages
                        # from the store instead of loading its history.
                        source = stored_messages_source(self._port)
                        if source is None:
                            state = await self._port.snapshot(call, context_id)
                        else:
                            reads = await source.stored_messages(call, state)
                    receipts = await self._port.read_receipt_work(call, state)
                except ContextRuntimeUnavailableError as error:
                    unavailable.append(await self._unavailable(call, context_id, error))
                    continue
                if state.record.context_id != context_id:
                    raise ValueError("Search read returned another Context's state")
                owners[context_id] = _Owner(
                    state=state,
                    reads=reads,
                    title=context_display_title(state.record),
                    workspace=_workspace_of(context_id, entries),
                    updated={}
                    if receipts is None
                    else {
                        item.item_id: item.updated_at
                        for item in receipts.items
                        if item.updated_at is not None
                    },
                )
            messages = await self._messages(owners, needle)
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
        # A workspace was last active when its subtree last changed Work, ran
        # or exchanged a message.
        latest: dict[ContextId, float] = {}
        for owner in owners.values():
            if owner.workspace is None:
                continue
            latest_message = owner.state.communication.latest_message()
            times = (
                latest.get(owner.workspace),
                *owner.updated.values(),
                *(
                    run.transitioned_at or run.started_at or run.admitted_at
                    for run in legacy_runs.retained_runs(owner.state)
                ),
                *(
                    admission.lifecycle.settled_at or admission.admitted_at
                    for admission in owner.state.code_runs.admissions
                    if admission.lifecycle is not None
                ),
                None if latest_message is None else latest_message.occurred_at,
            )
            recorded = [at for at in times if at is not None]
            if recorded:
                latest[owner.workspace] = max(recorded)
        for context_id, owner in owners.items():
            if owner.state.record.layer is not AgentRole.WORKSPACE:
                continue
            instructions = rendered_text(owner.state.record.instructions)
            if not (_contains(owner.title, needle) or _contains(instructions, needle)):
                continue
            yield DashboardWorkspaceSearchHit(
                context_id=context_id,
                at=None if context_id not in latest else OccurredAt(latest[context_id]),
                title=owner.title,
                instructions=None
                if owner.state.record.title is None and _contains(owner.title, needle)
                else excerpt(instructions, needle),
                work_item_count=sum(
                    len(other.state.work.items)
                    for other in owners.values()
                    if other.workspace == context_id
                ),
            )

    @staticmethod
    def _work_items(
        owners: Mapping[ContextId, _Owner], needle: str
    ) -> Iterable[DashboardWorkItemSearchHit]:
        for context_id, owner in owners.items():
            for item in owner.state.work.items:
                title = rendered_text(item.goal)
                if not _contains(title, needle):
                    continue
                yield DashboardWorkItemSearchHit(
                    context_id=context_id,
                    at=owner.updated.get(item.work_item_id),
                    work_item_id=item.work_item_id,
                    title=excerpt(title, needle),
                    phase=DashboardContextWorkPhase(item.phase.value),
                    workspace_title=_workspace_title(owners, context_id),
                )

    @staticmethod
    async def _messages(
        owners: Mapping[ContextId, _Owner], needle: str
    ) -> list[DashboardMessageSearchHit]:
        """The text Messages that contain the needle, in each Context's order.

        A current view's Messages are paged from the store: the search decodes
        each Message of the Channels the Dashboard shows once, holding one page
        at a time.
        """

        # A message is one result however many Contexts' states hold its Channel.
        hits: dict[tuple[ChannelId, MessageId], DashboardMessageSearchHit] = {}
        for context_id, owner in owners.items():
            state = owner.state
            shown = reader_channel_ids(state)
            async for message in _shown_messages(owner, shown):
                content = message.content
                if (
                    message.channel_id not in shown
                    or (message.channel_id, message.message_id) in hits
                    or not isinstance(content, TextMessageContent)
                    or not _may_contain(content.text, needle)
                ):
                    continue
                sender = state.communication.endpoint(
                    message.sender_endpoint_id
                ).endpoint.descriptor
                # Another Agent writing here is delegation, not the person's
                # conversation with this Context's Agent.
                if (
                    isinstance(sender, ContextEndpointDescriptor)
                    and sender.context_id != context_id
                ):
                    continue
                text = rendered_text(content.text)
                if not _contains(text, needle):
                    continue
                identity = endpoint_identity(state, message.sender_endpoint_id)
                hits[message.channel_id, message.message_id] = (
                    DashboardMessageSearchHit(
                        context_id=context_id,
                        at=message.occurred_at,
                        channel_id=message.channel_id,
                        message_id=message.message_id,
                        excerpt=excerpt(text, needle),
                        sender=DashboardSearchSender.PERSON
                        if identity.is_operator
                        else DashboardSearchSender.AGENT
                        if isinstance(sender, ContextEndpointDescriptor)
                        else DashboardSearchSender.OTHER,
                        sender_name=owner.title
                        if isinstance(sender, ContextEndpointDescriptor)
                        else identity.display_name,
                        conversation_title=None
                        if state.record.layer is AgentRole.PERSONAL
                        else owner.title,
                    )
                )
        return list(hits.values())

    async def _files(
        self,
        call: BoundaryCallContext,
        owners: Mapping[ContextId, _Owner],
        needle: str,
        limit: int,
    ) -> Result[tuple[list[DashboardFileSearchHit], bool], BoundaryError]:
        delivered: dict[str, _Delivery] = {}
        for context_id, owner in owners.items():
            for version in work_results(owner.state).current():
                location = version.file.resource.location
                delivered[version.file.path] = _Delivery(
                    owner=context_id,
                    result_id=version.ref.result_id,
                    at=version.occurred_at,
                    name=version.file.resource.name,
                    root=None if location is None else FilesystemRoot(location.root),
                    path=version.file.resource.name
                    if location is None
                    else location.path,
                )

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
