"""Pure reader-attention queries over one materialized communication state.

Attention is derived from the same Messages the rest of the communication
queries read, never from a second stored view. The per-Channel and the
reader-wide projection share one classification pass so a Channel badge and a
whole-Job total can never disagree about the same Message.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from enum import StrEnum, unique
from typing import NamedTuple

from perdura.abi.notice.message import require_closed_frozen_model_instance
from perdura.abi.plugin.interaction_protocol import ApprovalRequest
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    InteractionRequestContent,
    MediaMessageContent,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.read_index import (
    CommunicationReadIndex,
    communication_index,
)
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.communication.stored_messages import StoredMessage, UnreadTally
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    RunId,
)
from pydantic import BaseModel, ConfigDict, Field


@unique
class AttentionKind(StrEnum):
    PENDING_INTERACTION = "pending_interaction"
    UNREAD = "unread"


class CommunicationAttention(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    kind: AttentionKind
    message_id: MessageId
    channel_id: ChannelId


class CommunicationAttentionSummary(BaseModel):
    """Reader attention derived from Messages and the canonical Channel cursor."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    unread_info_message_count: int = Field(ge=0)
    first_unread_info_message_id: MessageId | None
    latest_unread_info_message_id: MessageId | None = None
    pending_request_count: int = Field(ge=0)
    first_pending_request_message_id: MessageId | None


def pending_attention(
    state: CommunicationState,
    reader_endpoint_id: EndpointId,
    *,
    owner: tuple[ContextId, RunId] | None = None,
) -> PostedCommunicationMessage | None:
    """Return the oldest unresolved request visible to one reader.

    ``owner`` narrows the same canonical Message scan for callers whose
    completion boundary belongs to one exact Context/Run pair. Run auto-confirm uses
    ``pending_owned_interaction`` instead of this reader scan.
    """

    current = _state(state)
    index = communication_index(current)
    for message in current.all_messages():
        if not isinstance(message.content, InteractionRequestContent):
            continue
        if (
            owner is not None
            and (message.content.context_id, message.content.run_id) != owner
        ):
            continue
        if not index.is_member(message.channel_id, reader_endpoint_id):
            continue
        if index.response_for(message.message_id) is not None:
            continue
        if not _awaits_operator_decision(message.content):
            continue
        return message
    return None


def pending_owned_interaction(
    state: CommunicationState,
    context_id: ContextId,
    run_id: RunId | None,
    *,
    eligible: Callable[[InteractionRequestContent], bool] | None = None,
) -> PostedCommunicationMessage | None:
    """Return the oldest unresolved interaction request this Task owns.

    Membership of any particular reader is irrelevant: a mailbox or other
    user-session Channel is still this Task's request. Reader attention stays
    on ``pending_attention``. The Run auto-confirm predicate then decides
    whether the request is a ConfirmationRequest it can answer. Passing no Run
    restricts ownership to the Context; ``eligible`` filters within this same
    ordered scan without changing existing exact-Run callers. It reads only
    the unanswered requests, which a current view holds in full.
    """

    for message in _state(state).open_requests():
        content = message.content
        if not isinstance(content, InteractionRequestContent):
            continue
        if content.context_id != context_id:
            continue
        if run_id is not None and content.run_id != run_id:
            continue
        if not _awaits_operator_decision(content):
            continue
        if eligible is not None and not eligible(content):
            continue
        return message
    return None


def attention_for(
    state: CommunicationState,
    reader_endpoint_id: EndpointId,
    *,
    unanswerable_runs: frozenset[tuple[ContextId, RunId]],
) -> CommunicationAttention | None:
    """Derive pending-before-unread attention without a second state store."""

    current = _state(state)
    summary = attention_summary(
        current,
        reader_endpoint_id,
        unanswerable_runs=unanswerable_runs,
    )
    if summary.first_pending_request_message_id is not None:
        pending = current.posted_message(summary.first_pending_request_message_id)
        return CommunicationAttention(
            kind=AttentionKind.PENDING_INTERACTION,
            message_id=pending.message_id,
            channel_id=pending.channel_id,
        )
    if summary.first_unread_info_message_id is not None:
        message = current.posted_message(summary.first_unread_info_message_id)
        return CommunicationAttention(
            kind=AttentionKind.UNREAD,
            message_id=message.message_id,
            channel_id=message.channel_id,
        )
    return None


class _AttentionScan(NamedTuple):
    """One classification of every Message, kept in Message order.

    Both the per-Channel and the reader-wide projection read this, so neither can
    classify a Message the other would classify differently. `unread` and
    `pending` stay flat and ordered because the reader-wide target is the
    earliest Message across Channels, which a per-Channel grouping alone cannot
    answer — Channels first appear in the order their first Message does, not in
    the order their first *unread* Message does.
    """

    channels: tuple[ChannelId, ...]
    unread: tuple[tuple[ChannelId, MessageId], ...]
    pending: tuple[tuple[ChannelId, MessageId], ...]


def _awaits_operator_decision(content: InteractionRequestContent) -> bool:
    """A host-policy explanation is visible and does not wait for a person."""

    request = content.request
    return not (isinstance(request, ApprovalRequest) and not request.waits_for_decision)


def _is_seen(
    index: CommunicationReadIndex,
    channel_id: ChannelId,
    reader_endpoint_ids: frozenset[EndpointId],
    message_index: int,
) -> bool:
    """Whether any of the reader's Endpoints has already read past this Message.

    One person can hold several Endpoints in one Channel — one per Task they are
    talking to — but reads the Channel once. Marking seen advances whichever
    Endpoint the surface was bound to, so requiring every cursor to cover the
    Message would leave it unread forever.
    """

    return any(
        cursor is not None and message_index <= cursor.through_index
        for cursor in (
            index.read_cursor(channel_id, endpoint_id)
            for endpoint_id in reader_endpoint_ids
        )
    )


def _classify(
    index: CommunicationReadIndex,
    message_index: int,
    message: PostedCommunicationMessage,
    reader_endpoint_ids: frozenset[EndpointId],
    *,
    unanswerable_runs: frozenset[tuple[ContextId, RunId]],
) -> AttentionKind | None:
    """What one Message the reader can see asks of them, if anything."""

    if isinstance(message.content, InteractionRequestContent):
        if not _awaits_operator_decision(message.content):
            return None
        if (message.content.context_id, message.content.run_id) in unanswerable_runs:
            return None
        if index.response_for(message.message_id) is None:
            return AttentionKind.PENDING_INTERACTION
        return None
    if message.sender_endpoint_id in reader_endpoint_ids:
        return None
    if _is_seen(index, message.channel_id, reader_endpoint_ids, message_index):
        return None
    return AttentionKind.UNREAD


def _attention_scan(
    state: CommunicationState,
    reader_endpoint_ids: frozenset[EndpointId],
    *,
    unanswerable_runs: frozenset[tuple[ContextId, RunId]],
) -> _AttentionScan:
    current = _state(state)
    index = communication_index(current)
    channels: dict[ChannelId, None] = {}
    unread: list[tuple[ChannelId, MessageId]] = []
    pending: list[tuple[ChannelId, MessageId]] = []
    for message_index, message in enumerate(current.all_messages()):
        if index.members(message.channel_id).isdisjoint(reader_endpoint_ids):
            continue
        channels.setdefault(message.channel_id)
        kind = _classify(
            index,
            message_index,
            message,
            reader_endpoint_ids,
            unanswerable_runs=unanswerable_runs,
        )
        if kind is AttentionKind.PENDING_INTERACTION:
            pending.append((message.channel_id, message.message_id))
        elif kind is AttentionKind.UNREAD:
            unread.append((message.channel_id, message.message_id))
    return _AttentionScan(
        channels=tuple(channels),
        unread=tuple(unread),
        pending=tuple(pending),
    )


def pending_requests_for_reader(
    state: CommunicationState,
    reader_endpoint_ids: frozenset[EndpointId],
    *,
    unanswerable_runs: frozenset[tuple[ContextId, RunId]],
) -> tuple[PostedCommunicationMessage, ...]:
    """Return canonical requests using the same classification as attention badges."""

    current = _state(state)
    scan = _attention_scan(
        current, reader_endpoint_ids, unanswerable_runs=unanswerable_runs
    )
    index = communication_index(current)
    return tuple(
        message
        for _, message_id in scan.pending
        if (message := index.message(message_id)) is not None
    )


def unread_alerts_for_reader(
    state: CommunicationState,
    reader_endpoint_ids: frozenset[EndpointId],
) -> tuple[PostedCommunicationMessage, ...]:
    """Return the alert Messages the same classification counts as unread.

    An alert is an ordinary unread Message that also notifies its reader, so it
    stops being one exactly when the reader's cursor covers it.
    """

    current = _state(state)
    scan = _attention_scan(current, reader_endpoint_ids, unanswerable_runs=frozenset())
    index = communication_index(current)
    return tuple(
        message
        for _, message_id in scan.unread
        if (message := index.message(message_id)) is not None and message.alert
    )


# A Context's deliveries are derived from its newest Messages only; a Context
# that holds more states so, and the reader is told the answer is not complete.
DELIVERY_ENTRY_BOUND = 500


class DeliveredMessage(NamedTuple):
    """One Message an Agent sent the reader, and whether the reader has read it."""

    message_id: MessageId
    channel_id: ChannelId
    occurred_at: OccurredAt
    unread: bool


class DeliveredMessages(NamedTuple):
    """One Context's deliveries to one reader, each group oldest first.

    `unread` and `read` are disjoint and sorted by `(occurred_at, message_id)`,
    so a reader pages and bounds them by time without walking them. `truncated`
    is set when older Messages were left unexamined.
    """

    unread: tuple[DeliveredMessage, ...]
    read: tuple[DeliveredMessage, ...]
    truncated: bool


_DELIVERIES: DerivedIndex[
    CommunicationState,
    dict[tuple[ContextId, frozenset[EndpointId]], DeliveredMessages],
] = DerivedIndex()


def is_delivery(
    index: CommunicationReadIndex,
    message: PostedCommunicationMessage,
    owner: ContextId,
) -> bool:
    """Text or media the Context's own Agent sent.

    A message another Agent wrote into the conversation, such as the parent's
    instruction that opened a workspace, is addressed to this Agent and is not
    something the person was sent.
    """

    if not isinstance(message.content, TextMessageContent | MediaMessageContent):
        return False
    sender = index.endpoint(message.sender_endpoint_id)
    return (
        sender is not None
        and isinstance(sender.endpoint.descriptor, ContextEndpointDescriptor)
        and sender.endpoint.descriptor.context_id == owner
    )


def delivered_messages_for_reader(
    state: CommunicationState,
    reader_endpoint_ids: frozenset[EndpointId],
    *,
    owner: ContextId,
) -> DeliveredMessages:
    """The Messages the Agent of Context `owner` sent this reader, read or not.

    Unread is the attention classification's own answer, so a delivery and a
    Channel badge cannot disagree. The walk starts at the newest Message and
    stops at `DELIVERY_ENTRY_BOUND` deliveries, and its answer is held beside the
    state value, so a log advance that leaves the communication state alone
    costs nothing.
    """

    current = _state(state)
    held = _DELIVERIES.of(current, dict)
    key = (owner, reader_endpoint_ids)
    answer = held.get(key)
    if answer is None:
        answer = held[key] = _delivered_messages(current, reader_endpoint_ids, owner)
    return answer


def _delivered_messages(
    state: CommunicationState,
    reader_endpoint_ids: frozenset[EndpointId],
    owner: ContextId,
) -> DeliveredMessages:
    index = communication_index(state)
    messages = state.all_messages()
    unread: list[DeliveredMessage] = []
    read: list[DeliveredMessage] = []
    truncated = False
    for message_index in range(len(messages) - 1, -1, -1):
        message = messages[message_index]
        if not is_delivery(index, message, owner) or index.members(
            message.channel_id
        ).isdisjoint(reader_endpoint_ids):
            continue
        if len(unread) + len(read) >= DELIVERY_ENTRY_BOUND:
            truncated = True
            break
        kind = _classify(
            index,
            message_index,
            message,
            reader_endpoint_ids,
            unanswerable_runs=frozenset(),
        )
        entry = DeliveredMessage(
            message.message_id,
            message.channel_id,
            message.occurred_at,
            kind is AttentionKind.UNREAD,
        )
        (unread if entry.unread else read).append(entry)
    key = _delivery_order
    return DeliveredMessages(
        unread=tuple(sorted(unread, key=key)),
        read=tuple(sorted(read, key=key)),
        truncated=truncated,
    )


def _delivery_order(entry: DeliveredMessage) -> tuple[OccurredAt, str]:
    return entry.occurred_at, str(entry.message_id)


def _channel_counts(
    entries: tuple[tuple[ChannelId, MessageId], ...],
) -> tuple[Counter[ChannelId], dict[ChannelId, MessageId]]:
    counts: Counter[ChannelId] = Counter()
    firsts: dict[ChannelId, MessageId] = {}
    for channel_id, message_id in entries:
        counts[channel_id] += 1
        firsts.setdefault(channel_id, message_id)
    return counts, firsts


def attention_by_channel(
    state: CommunicationState,
    reader_endpoint_ids: frozenset[EndpointId],
    *,
    unanswerable_runs: frozenset[tuple[ContextId, RunId]],
) -> Mapping[ChannelId, CommunicationAttentionSummary]:
    """Project one reader's attention per Channel.

    Attention means "this needs you". A request whose owning Task can no longer
    consume a reply needs nobody, so the caller states which Tasks those are.
    Communication does not read Task lifecycle itself; it is handed the set.

    The reader is stated as the set of Endpoints they hold, so a Message reachable
    through several of them is one Message and not one per Endpoint.

    Only Channels the reader can see appear: a Channel that cannot reach them has
    nothing to say to them, which is not the same as having nothing unread.
    """

    scan = _attention_scan(
        state,
        reader_endpoint_ids,
        unanswerable_runs=unanswerable_runs,
    )
    unread_counts, first_unread = _channel_counts(scan.unread)
    latest_unread = dict(scan.unread)
    pending_counts, first_pending = _channel_counts(scan.pending)
    return {
        channel_id: CommunicationAttentionSummary(
            unread_info_message_count=unread_counts[channel_id],
            first_unread_info_message_id=first_unread.get(channel_id),
            latest_unread_info_message_id=latest_unread.get(channel_id),
            pending_request_count=pending_counts[channel_id],
            first_pending_request_message_id=first_pending.get(channel_id),
        )
        for channel_id in scan.channels
    }


def attention_summary(
    state: CommunicationState,
    reader_endpoint_id: EndpointId,
    *,
    unanswerable_runs: frozenset[tuple[ContextId, RunId]],
) -> CommunicationAttentionSummary:
    """Project all reader attention as the reader-wide total of the same scan.

    Reading the same classification the per-Channel projection reads is what
    keeps a Channel badge and this one from disagreeing: there is no second walk
    that could reach a different answer about the same Message.
    """

    scan = _attention_scan(
        state,
        frozenset({reader_endpoint_id}),
        unanswerable_runs=unanswerable_runs,
    )
    return CommunicationAttentionSummary(
        unread_info_message_count=len(scan.unread),
        first_unread_info_message_id=scan.unread[0][1] if scan.unread else None,
        pending_request_count=len(scan.pending),
        first_pending_request_message_id=scan.pending[0][1] if scan.pending else None,
    )


def attention_by_reader(
    state: CommunicationState,
    reader_endpoint_ids: tuple[EndpointId, ...],
    *,
    unanswerable_runs: frozenset[tuple[ContextId, RunId]],
) -> Mapping[EndpointId, CommunicationAttentionSummary]:
    """`attention_summary` for each reader, from one walk over the Messages.

    Each reader is one Endpoint, exactly as `attention_summary` takes it, and
    each Message is classified once per reader that can see it, by the same
    classification. A caller that needs every Task's own badge asks once
    instead of walking the whole history once per Task.
    """

    current = _state(state)
    index = communication_index(current)
    readers = frozenset(reader_endpoint_ids)
    unread: dict[EndpointId, list[MessageId]] = {}
    pending: dict[EndpointId, list[MessageId]] = {}
    for message_index, message in enumerate(current.all_messages()):
        for reader in index.members(message.channel_id) & readers:
            kind = _classify(
                index,
                message_index,
                message,
                frozenset({reader}),
                unanswerable_runs=unanswerable_runs,
            )
            if kind is AttentionKind.PENDING_INTERACTION:
                pending.setdefault(reader, []).append(message.message_id)
            elif kind is AttentionKind.UNREAD:
                unread.setdefault(reader, []).append(message.message_id)
    return {
        reader: CommunicationAttentionSummary(
            unread_info_message_count=len(unread.get(reader, ())),
            first_unread_info_message_id=next(iter(unread.get(reader, ())), None),
            pending_request_count=len(pending.get(reader, ())),
            first_pending_request_message_id=next(iter(pending.get(reader, ())), None),
        )
        for reader in reader_endpoint_ids
    }


class ChannelAttentionFacts(NamedTuple):
    """What the store answers of one Channel a reader sees, for a current view.

    A current view holds only some Messages, so the attention classification
    is asked of the store instead: the unread Messages after the reader's
    cursor and the requests nobody answered. Every one of them is classified
    exactly as `_classify` classifies it over the complete state.
    """

    channel_id: ChannelId
    # The order of the Channel's first Message: Channels appear in this order.
    first_order: int
    unread: UnreadTally
    # The unanswered requests that wait for a person, oldest first.
    open_requests: tuple[StoredMessage, ...]


def _pending_in(
    facts: ChannelAttentionFacts,
    unanswerable_runs: frozenset[tuple[ContextId, RunId]],
) -> list[StoredMessage]:
    pending: list[StoredMessage] = []
    for stored in facts.open_requests:
        content = stored.message.content
        if not isinstance(content, InteractionRequestContent):
            raise ValueError("An open request is not an interaction request")
        if not _awaits_operator_decision(content):
            continue
        if (content.context_id, content.run_id) in unanswerable_runs:
            continue
        pending.append(stored)
    return pending


def stored_attention_by_channel(
    facts: tuple[ChannelAttentionFacts, ...],
    *,
    unanswerable_runs: frozenset[tuple[ContextId, RunId]],
) -> Mapping[ChannelId, CommunicationAttentionSummary]:
    """`attention_by_channel` from the store's facts of each Channel."""

    summaries: dict[ChannelId, CommunicationAttentionSummary] = {}
    for channel in sorted(facts, key=lambda item: item.first_order):
        pending = _pending_in(channel, unanswerable_runs)
        summaries[channel.channel_id] = CommunicationAttentionSummary(
            unread_info_message_count=channel.unread.count,
            first_unread_info_message_id=channel.unread.first,
            latest_unread_info_message_id=channel.unread.latest,
            pending_request_count=len(pending),
            first_pending_request_message_id=pending[0].message.message_id
            if pending
            else None,
        )
    return summaries


def stored_pending_requests(
    facts: tuple[ChannelAttentionFacts, ...],
) -> tuple[PostedCommunicationMessage, ...]:
    """`pending_requests_for_reader`, with no unanswerable Run, from the store's facts."""

    return tuple(
        stored.message
        for stored in sorted(
            stored for channel in facts for stored in _pending_in(channel, frozenset())
        )
    )


def stored_unread_alerts(
    facts: tuple[ChannelAttentionFacts, ...],
) -> tuple[PostedCommunicationMessage, ...]:
    """`unread_alerts_for_reader` from the store's facts."""

    return tuple(
        stored.message
        for stored in sorted(
            stored for channel in facts for stored in channel.unread.alerts
        )
    )


def stored_delivered_messages(
    sent: tuple[StoredMessage, ...],
    reader_endpoint_ids: frozenset[EndpointId],
    *,
    read_through: Mapping[ChannelId, int],
) -> DeliveredMessages:
    """`delivered_messages_for_reader` from the Agent's newest stored Messages.

    `sent` is newest first, at most one more than `DELIVERY_ENTRY_BOUND`, of
    the text and media the Agent sent to Channels the reader sees.
    `read_through` is the reader's furthest cursor order in each Channel.
    """

    unread: list[DeliveredMessage] = []
    read: list[DeliveredMessage] = []
    for stored in sent[:DELIVERY_ENTRY_BOUND]:
        message = stored.message
        entry = DeliveredMessage(
            message.message_id,
            message.channel_id,
            message.occurred_at,
            message.sender_endpoint_id not in reader_endpoint_ids
            and stored.order > read_through.get(message.channel_id, -1),
        )
        (unread if entry.unread else read).append(entry)
    return DeliveredMessages(
        unread=tuple(sorted(unread, key=_delivery_order)),
        read=tuple(sorted(read, key=_delivery_order)),
        truncated=len(sent) > DELIVERY_ENTRY_BOUND,
    )


def _state(state: CommunicationState) -> CommunicationState:
    return require_closed_frozen_model_instance(
        state,
        model_type=CommunicationState,
        location="communication.attention_queries.state",
    )


__all__ = [
    "DELIVERY_ENTRY_BOUND",
    "AttentionKind",
    "ChannelAttentionFacts",
    "CommunicationAttention",
    "CommunicationAttentionSummary",
    "DeliveredMessage",
    "DeliveredMessages",
    "attention_by_channel",
    "attention_by_reader",
    "attention_for",
    "attention_summary",
    "delivered_messages_for_reader",
    "pending_attention",
    "pending_owned_interaction",
    "pending_requests_for_reader",
    "stored_attention_by_channel",
    "stored_delivered_messages",
    "stored_pending_requests",
    "stored_unread_alerts",
    "unread_alerts_for_reader",
]
