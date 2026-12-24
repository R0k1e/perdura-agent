"""Explicit paged reads of a Context's stored Messages, for query paths.

A current view holds only some Messages (`perdura.kernel.context.held_messages`).
A Dashboard, API or history query that needs others asks the store through
`StoredMessageReads` instead of loading the complete state. Every read is
bounded to the Messages the state it serves knows: those whose order is below
`through`, the state's `message_count`. Messages never change once posted, so
a read over a newer store answers exactly as that state would.

No read truncates silently: a page returns what it was asked for, and its
caller asks for one more to learn whether more exist.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, NamedTuple, Protocol

from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    RunId,
)

if TYPE_CHECKING:
    from perdura.kernel.inbox.models import InboxEntry, SettledKey


class StoredMessage(NamedTuple):
    """One stored Message at its order."""

    order: int
    message: PostedCommunicationMessage


class ReplyEdge(NamedTuple):
    """One Message of a Channel that replies to another."""

    order: int
    message_id: MessageId
    reply_to: MessageId


class ChannelTally(NamedTuple):
    """How many Messages one Channel holds, and its first and newest."""

    message_count: int
    first_order: int | None
    latest: StoredMessage | None


class UnreadTally(NamedTuple):
    """The Messages of one Channel a reader has not read.

    They are those after the reader's cursor that the reader did not send and
    that are not interaction requests, which are classified apart.
    """

    count: int
    first: MessageId | None
    latest: MessageId | None
    # The unread ones that also notify the reader, oldest first.
    alerts: tuple[StoredMessage, ...]


class RequestOwner(NamedTuple):
    """The owner one interaction request names."""

    message_id: MessageId
    context_id: ContextId
    run_id: RunId | None


class ExchangeTimes(NamedTuple):
    """When the Agent sent a reader text or media, and when the reader answered."""

    received: tuple[OccurredAt, ...]
    answered: tuple[OccurredAt, ...]


class StoredMessageReads(Protocol):
    """Paged reads of one Context's stored Messages below one order."""

    @property
    def through(self) -> int:
        """The count of Messages the served state knows; every order is below it."""
        ...

    async def by_id(
        self, message_ids: Iterable[MessageId]
    ) -> Mapping[MessageId, StoredMessage]:
        """The Messages with these identities; an absent one is left out."""
        ...

    async def settled_inputs(
        self, keys: Iterable[SettledKey]
    ) -> tuple[InboxEntry, ...]:
        """The settled Inbox entries these keys name; an absent one is left out."""
        ...

    async def channel_page(
        self,
        channel_id: ChannelId,
        *,
        before: int | None,
        limit: int,
        sender: EndpointId | None = None,
        kind: MessageContentKind | None = None,
    ) -> tuple[StoredMessage, ...]:
        """At most `limit` of one Channel's Messages before `before`, newest first."""
        ...

    async def channel_tally(self, channel_id: ChannelId) -> ChannelTally:
        """One Channel's Message count, first order and newest Message."""
        ...

    async def unread(
        self,
        channel_id: ChannelId,
        *,
        after: int,
        readers: frozenset[EndpointId],
    ) -> UnreadTally:
        """What `readers` have not read of one Channel after the order `after`."""
        ...

    async def open_requests(self, channel_id: ChannelId) -> tuple[StoredMessage, ...]:
        """One Channel's unanswered requests that wait for a person, oldest first."""
        ...

    async def requests(self) -> tuple[StoredMessage, ...]:
        """Every interaction request of the Context, oldest first."""
        ...

    async def request_owners(
        self, runs: frozenset[tuple[ContextId, RunId]]
    ) -> tuple[RequestOwner, ...]:
        """The interaction requests of these Runs, oldest first."""
        ...

    async def responses_to(
        self, request_ids: Iterable[MessageId]
    ) -> Mapping[MessageId, StoredMessage]:
        """The first interaction response to each of these requests that has one."""
        ...

    async def reply_edges(self, channel_id: ChannelId) -> tuple[ReplyEdge, ...]:
        """Every reply of one Channel, oldest first."""
        ...

    async def sent_by(
        self,
        channel_ids: frozenset[ChannelId],
        senders: frozenset[EndpointId],
        *,
        kinds: frozenset[MessageContentKind],
        limit: int,
    ) -> tuple[StoredMessage, ...]:
        """At most `limit` of the newest Messages these Endpoints sent, newest first."""
        ...

    async def exchange_times(
        self,
        channel_ids: frozenset[ChannelId],
        *,
        agents: frozenset[EndpointId],
        readers: frozenset[EndpointId],
    ) -> ExchangeTimes:
        """When `agents` sent text or media, and `readers` answered a request."""
        ...

    async def any_directed_text(self, senders: frozenset[EndpointId]) -> bool:
        """Whether one of these Endpoints ever sent a directed text Message."""
        ...

    async def page(
        self,
        *,
        after: int,
        limit: int,
        channel_ids: frozenset[ChannelId] | None = None,
        with_attachments: bool = False,
    ) -> tuple[StoredMessage, ...]:
        """At most `limit` Messages after the order `after`, oldest first."""
        ...


__all__ = [
    "ChannelTally",
    "ExchangeTimes",
    "ReplyEdge",
    "RequestOwner",
    "StoredMessage",
    "StoredMessageReads",
    "UnreadTally",
]
