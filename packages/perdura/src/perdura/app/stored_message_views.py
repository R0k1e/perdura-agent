"""Query paths over a current view, reading the Messages it lacks from the store.

A current view holds only some of a Context's Messages. A query that would
walk all of them asks the store in pages instead (`StoredMessageReads`), and a
view it renders is given the few Messages it names: each one shown, its reply
parents to the root, and the response to each request. A complete state needs
neither and is answered as before; both give the same answer.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from typing import Protocol, runtime_checkable

from perdura.app.application_boundary import BoundaryCallContext
from perdura.kernel.communication.attention_queries import (
    DELIVERY_ENTRY_BOUND,
    ChannelAttentionFacts,
    CommunicationAttentionSummary,
    DeliveredMessages,
    stored_attention_by_channel,
    stored_delivered_messages,
)
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.read_index import communication_index
from perdura.kernel.communication.stored_messages import (
    StoredMessage,
    StoredMessageReads,
)
from perdura.kernel.context.history_not_loaded import MessageNotLoaded
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    RunId,
)


@runtime_checkable
class StoredMessagesSource(Protocol):
    """A read port that pages a Context's stored Messages for a state it served."""

    async def stored_messages(
        self, call: BoundaryCallContext, state: ContextState
    ) -> StoredMessageReads: ...


def stored_messages_source(port: object) -> StoredMessagesSource | None:
    """The port's paged Message reads; a port over complete states keeps none."""

    return port if isinstance(port, StoredMessagesSource) else None


async def holding_settled_inputs(
    reads: StoredMessageReads, state: ContextState, message_ids: frozenset[MessageId]
) -> ContextState:
    """The state also holding the settled inputs these Messages were received as.

    A view of a Message reads who took it in, and that input has often ended.
    """

    keys = state.inbox.settled_keys_of(message_ids)
    if not keys:
        return state
    return state.model_copy(
        update={"inbox": state.inbox.holding_settled(await reads.settled_inputs(keys))}
    )


async def holding(
    reads: StoredMessageReads,
    state: ContextState,
    messages: Iterable[StoredMessage],
) -> ContextState:
    """The state, its current view also holding what a view of these Messages reads.

    That is each Message, its reply parents to the root and the response to
    each request among them. A complete state already holds all of them.
    """

    pending = list(messages)
    state = await holding_settled_inputs(
        reads, state, frozenset(stored.message.message_id for stored in pending)
    )
    if state.communication.held is None:
        return state
    done: set[str] = set()
    while pending:
        parents = set()
        requests = []
        for stored in pending:
            message = stored.message
            if str(message.message_id) in done:
                continue
            done.add(str(message.message_id))
            state = state.with_read_message(message, stored.order)
            if message.reply_to is not None and str(message.reply_to) not in done:
                parents.add(message.reply_to)
            if isinstance(message.content, InteractionRequestContent):
                requests.append(message.message_id)
        found = [
            *(await reads.by_id(parents)).values(),
            *(await reads.responses_to(requests)).values(),
        ]
        pending = [
            stored for stored in found if str(stored.message.message_id) not in done
        ]
    return state


async def resolving[ResultT](
    reads: StoredMessageReads,
    state: ContextState,
    read: Callable[[ContextState], Awaitable[ResultT]],
) -> ResultT:
    """`read` of the state, given each Message by id that it finds missing.

    A read that meets a Message the view does not hold refuses with
    `MessageNotLoaded`; that Message is read from the store with what a view
    of it reads, and the read runs again. Each retry holds one more Message.
    """

    while True:
        try:
            return await read(state)
        except MessageNotLoaded as refusal:
            found = (await reads.by_id((refusal.message_id,))).get(refusal.message_id)
            if found is None or state.communication.holds_message(refusal.message_id):
                raise
            state = await holding(reads, state, (found,))


# How many Messages one page of a walk over the store reads.
STORED_PAGE_SIZE = 500


async def stored_pages(
    reads: StoredMessageReads,
    *,
    channel_ids: frozenset[ChannelId] | None = None,
    with_attachments: bool = False,
) -> AsyncIterator[StoredMessage]:
    """Every stored Message the reads know, oldest first, one page at a time.

    A walk holds one page in memory, never the whole history; it costs one
    decode per Message it passes.
    """

    after = -1
    while True:
        page = await reads.page(
            after=after,
            limit=STORED_PAGE_SIZE,
            channel_ids=channel_ids,
            with_attachments=with_attachments,
        )
        for stored in page:
            yield stored
        if len(page) < STORED_PAGE_SIZE:
            return
        after = page[-1].order


def _readers_channels(
    state: ContextState, readers: frozenset[EndpointId]
) -> tuple[ChannelId, ...]:
    index = communication_index(state.communication)
    return tuple(
        channel.definition.channel_id
        for channel in state.communication.channels
        if not index.members(channel.definition.channel_id).isdisjoint(readers)
    )


def read_through(
    state: ContextState, readers: frozenset[EndpointId]
) -> dict[ChannelId, int]:
    """The furthest order any of the readers' cursors stands on, per Channel."""

    furthest: dict[ChannelId, int] = {}
    for cursor in state.communication.channel_read_cursors:
        if cursor.reader_endpoint_id in readers:
            furthest[cursor.channel_id] = max(
                furthest.get(cursor.channel_id, -1), cursor.through_index
            )
    return furthest


async def stored_attention_facts(
    reads: StoredMessageReads,
    state: ContextState,
    readers: frozenset[EndpointId],
) -> tuple[ChannelAttentionFacts, ...]:
    """What the store answers of each Channel the readers see that has Messages.

    Unread Messages are counted, not read; only unread alerts and unanswered
    requests are read, so a reader with no cursor costs counts alone.
    """

    through = read_through(state, readers)
    facts: list[ChannelAttentionFacts] = []
    for channel_id in _readers_channels(state, readers):
        tally = await reads.channel_tally(channel_id)
        if tally.first_order is None:
            continue
        facts.append(
            ChannelAttentionFacts(
                channel_id=channel_id,
                first_order=tally.first_order,
                unread=await reads.unread(
                    channel_id, after=through.get(channel_id, -1), readers=readers
                ),
                open_requests=await reads.open_requests(channel_id),
            )
        )
    return tuple(sorted(facts, key=lambda item: item.first_order))


async def stored_channel_attention(
    reads: StoredMessageReads,
    facts: tuple[ChannelAttentionFacts, ...],
    pending: tuple[PostedCommunicationMessage, ...],
) -> Mapping[ChannelId, CommunicationAttentionSummary]:
    """`channel_attention` from the store's facts.

    A Run is unanswerable when one of its requests is not among `pending`.
    Only the Runs of unanswered requests can change what attention counts, so
    only their requests are asked for.
    """

    runs = frozenset(
        (content.context_id, content.run_id)
        for channel in facts
        for stored in channel.open_requests
        if isinstance(content := stored.message.content, InteractionRequestContent)
        and content.run_id is not None
    )
    pending_ids = frozenset(message.message_id for message in pending)
    unanswerable: frozenset[tuple[ContextId, RunId]] = frozenset(
        (owner.context_id, owner.run_id)
        for owner in await reads.request_owners(runs)
        if owner.run_id is not None and owner.message_id not in pending_ids
    )
    return stored_attention_by_channel(facts, unanswerable_runs=unanswerable)


def agent_endpoints(state: ContextState) -> frozenset[EndpointId]:
    """The Endpoints of the Context's own Agent: what it sends, it delivers."""

    owner = state.record.context_id
    return frozenset(
        endpoint.endpoint.endpoint_id
        for endpoint in state.communication.endpoints
        if isinstance(endpoint.endpoint.descriptor, ContextEndpointDescriptor)
        and endpoint.endpoint.descriptor.context_id == owner
    )


async def stored_delivered(
    reads: StoredMessageReads,
    state: ContextState,
    readers: frozenset[EndpointId],
) -> DeliveredMessages:
    """`delivered_messages_for_reader` from the Agent's newest stored Messages."""

    sent = await reads.sent_by(
        frozenset(_readers_channels(state, readers)),
        agent_endpoints(state),
        kinds=frozenset((MessageContentKind.TEXT, MessageContentKind.MEDIA)),
        limit=DELIVERY_ENTRY_BOUND + 1,
    )
    return stored_delivered_messages(
        sent, readers, read_through=read_through(state, readers)
    )


def readers_channels(
    state: ContextState, readers: frozenset[EndpointId]
) -> frozenset[ChannelId]:
    """The Channels at least one of the readers is a member of."""

    return frozenset(_readers_channels(state, readers))


__all__ = [
    "STORED_PAGE_SIZE",
    "StoredMessagesSource",
    "agent_endpoints",
    "holding",
    "read_through",
    "readers_channels",
    "resolving",
    "stored_attention_facts",
    "stored_channel_attention",
    "stored_delivered",
    "stored_messages_source",
    "stored_pages",
]
