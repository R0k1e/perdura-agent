"""One Context's stored Messages, read in pages off the event loop.

`ContextSupervisor.stored_messages` hands a query path this reader instead of
the complete state. Each call opens its own read-only snapshot of the store.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from functools import partial
from pathlib import Path

from anyio import to_thread
from perdura.infra.persistence.message_log.held_messages import (
    StoredMessageQueries,
    read_stored_messages,
)
from perdura.kernel.communication.models import MessageContentKind
from perdura.kernel.communication.stored_messages import (
    ChannelTally,
    ExchangeTimes,
    ReplyEdge,
    RequestOwner,
    StoredMessage,
    UnreadTally,
)
from perdura.kernel.inbox.models import InboxEntry, SettledKey
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    RunId,
)


class SupervisedStoredMessages:
    """`StoredMessageReads` over one Context's store, below one order."""

    def __init__(self, path: Path, *, context_id: ContextId, through: int) -> None:
        self._path = path
        self._owner = str(context_id)
        self._through = through

    @property
    def through(self) -> int:
        return self._through

    async def _read[ResultT](
        self, read: Callable[[StoredMessageQueries], ResultT]
    ) -> ResultT:
        return await to_thread.run_sync(
            partial(
                read_stored_messages,
                self._path,
                owner_id=self._owner,
                through=self._through,
                read=read,
            )
        )

    async def by_id(
        self, message_ids: Iterable[MessageId]
    ) -> Mapping[MessageId, StoredMessage]:
        wanted = tuple(message_ids)
        if not wanted:
            return {}
        return await self._read(lambda queries: queries.by_id(wanted))

    async def settled_inputs(
        self, keys: Iterable[SettledKey]
    ) -> tuple[InboxEntry, ...]:
        wanted = tuple(keys)
        if not wanted:
            return ()
        return await self._read(lambda queries: queries.settled_inputs(wanted))

    async def channel_page(
        self,
        channel_id: ChannelId,
        *,
        before: int | None,
        limit: int,
        sender: EndpointId | None = None,
        kind: MessageContentKind | None = None,
    ) -> tuple[StoredMessage, ...]:
        return await self._read(
            lambda queries: queries.channel_page(
                channel_id, before=before, limit=limit, sender=sender, kind=kind
            )
        )

    async def channel_tally(self, channel_id: ChannelId) -> ChannelTally:
        return await self._read(lambda queries: queries.channel_tally(channel_id))

    async def unread(
        self,
        channel_id: ChannelId,
        *,
        after: int,
        readers: frozenset[EndpointId],
    ) -> UnreadTally:
        return await self._read(
            lambda queries: queries.unread(channel_id, after=after, readers=readers)
        )

    async def open_requests(self, channel_id: ChannelId) -> tuple[StoredMessage, ...]:
        return await self._read(lambda queries: queries.open_requests(channel_id))

    async def requests(self) -> tuple[StoredMessage, ...]:
        return await self._read(lambda queries: queries.requests())

    async def request_owners(
        self, runs: frozenset[tuple[ContextId, RunId]]
    ) -> tuple[RequestOwner, ...]:
        if not runs:
            return ()
        return await self._read(lambda queries: queries.request_owners(runs))

    async def responses_to(
        self, request_ids: Iterable[MessageId]
    ) -> Mapping[MessageId, StoredMessage]:
        wanted = tuple(request_ids)
        if not wanted:
            return {}
        return await self._read(lambda queries: queries.responses_to(wanted))

    async def reply_edges(self, channel_id: ChannelId) -> tuple[ReplyEdge, ...]:
        return await self._read(lambda queries: queries.reply_edges(channel_id))

    async def sent_by(
        self,
        channel_ids: frozenset[ChannelId],
        senders: frozenset[EndpointId],
        *,
        kinds: frozenset[MessageContentKind],
        limit: int,
    ) -> tuple[StoredMessage, ...]:
        return await self._read(
            lambda queries: queries.sent_by(
                channel_ids, senders, kinds=kinds, limit=limit
            )
        )

    async def exchange_times(
        self,
        channel_ids: frozenset[ChannelId],
        *,
        agents: frozenset[EndpointId],
        readers: frozenset[EndpointId],
    ) -> ExchangeTimes:
        return await self._read(
            lambda queries: queries.exchange_times(
                channel_ids, agents=agents, readers=readers
            )
        )

    async def any_directed_text(self, senders: frozenset[EndpointId]) -> bool:
        return await self._read(lambda queries: queries.any_directed_text(senders))

    async def page(
        self,
        *,
        after: int,
        limit: int,
        channel_ids: frozenset[ChannelId] | None = None,
        with_attachments: bool = False,
    ) -> tuple[StoredMessage, ...]:
        return await self._read(
            lambda queries: queries.page(
                after=after,
                limit=limit,
                channel_ids=channel_ids,
                with_attachments=with_attachments,
            )
        )


__all__ = ["SupervisedStoredMessages"]
