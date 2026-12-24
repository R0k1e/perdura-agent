"""Paged store reads answer each query exactly as the complete state does.

A Context's Message records are stored past the held bound in two Channels:
open and answered cards, alerts, reply chains, the reader's own Messages, and
a reader cursor in one Channel only. Every paged read, and every query built on
the store's answers, equals the same query over the complete state.
"""

from __future__ import annotations

import sqlite3
from operator import methodcaller
from pathlib import Path

import pytest
from helpers.communication_state import (
    complete_communication,
    context_endpoint,
    dashboard_endpoint,
)
from perdura.abi.plugin.endpoint import (
    context_endpoint_id,
    dashboard_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    ConfirmationResponse,
    InteractionIntent,
)
from perdura.infra.persistence.message_log.held_messages import (
    MESSAGE_PARTITION,
    StoredMessageQueries,
    read_held_message,
    read_stored_messages,
)
from perdura.infra.persistence.message_log.message_index import (
    rebuild_message_index_on,
)
from perdura.infra.persistence.message_log.record_payload import (
    pack_record_payload,
)
from perdura.kernel.communication.attention_queries import (
    DELIVERY_ENTRY_BOUND,
    ChannelAttentionFacts,
    attention_by_channel,
    delivered_messages_for_reader,
    pending_requests_for_reader,
    stored_attention_by_channel,
    stored_delivered_messages,
    stored_pending_requests,
    stored_unread_alerts,
    unread_alerts_for_reader,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageAddressing,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import messages_for_channel
from perdura.kernel.communication.read_index import communication_index
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    ChannelProjection,
    ChannelReadCursor,
    CommunicationState,
)
from perdura.kernel.communication.reply_queries import (
    reply_descendant_counts,
    reply_thread_for_channel,
    stored_reply_counts,
    stored_reply_thread,
)
from perdura.kernel.context.held_messages import (
    RECENT_MESSAGES_PER_CHANNEL,
    held_communication,
)
from perdura.kernel.messaging.actor_current_state import (
    ActorStateRecordValue,
    actor_state_record_key,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    RunId,
)

_CONTEXT = "context-1"
_AGENT = context_endpoint_id(ContextId(_CONTEXT))
_READER = dashboard_endpoint_id(_CONTEXT)
_READERS = frozenset({_READER})
_AMBIENT = im_session_endpoint_id("chat", "default", "ambient")
_OPERATOR = ChannelId("channel-operator")
_SIDE = ChannelId("channel-side")
# Past the held bound in each Channel, so a current view would hold only some.
_PER_CHANNEL = RECENT_MESSAGES_PER_CHANNEL + 8


def _text(
    index: int,
    channel_id: ChannelId,
    *,
    sender: EndpointId = _AGENT,
    reply_to: str | None = None,
    alert: bool = False,
) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId(f"{channel_id}-{index}"),
        channel_id=channel_id,
        sender_endpoint_id=sender,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text=f"text {index}"),
        attachments=(),
        reply_to=None if reply_to is None else MessageId(reply_to),
        occurred_at=OccurredAt(float(index)),
        origin=None,
        alert=alert,
    )


def _request(identity: str, run_id: str | None) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId(identity),
        channel_id=_OPERATOR,
        sender_endpoint_id=_AGENT,
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=ContextId(_CONTEXT),
            run_id=None if run_id is None else RunId(run_id),
            request=ConfirmationRequest(
                intent=InteractionIntent.CONFIRMATION, title="Go?", body="Go on?"
            ),
        ),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(0.5),
        origin=None,
    )


def _answer(identity: str, request: str) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId(identity),
        channel_id=_OPERATOR,
        sender_endpoint_id=_READER,
        content=InteractionResponseContent(
            kind=MessageContentKind.INTERACTION_RESPONSE,
            response=ConfirmationResponse(
                intent=InteractionIntent.CONFIRMATION, confirmed=True
            ),
        ),
        attachments=(),
        reply_to=MessageId(request),
        occurred_at=OccurredAt(0.6),
        origin=None,
    )


def _complete() -> CommunicationState:
    messages: list[PostedCommunicationMessage] = [
        _request("open-card", None),
        _request("answered-card", "run-1"),
        _answer("answer", "answered-card"),
        _request("open-run-card", "run-1"),
    ]
    for index in range(_PER_CHANNEL):
        for channel_id in (_OPERATOR, _SIDE):
            reply_to = None
            if index in (3, 4):
                reply_to = f"{channel_id}-{index - 1}"
            messages.append(
                _text(
                    index,
                    channel_id,
                    sender=_READER if index % 9 == 5 else _AGENT,
                    reply_to=reply_to,
                    alert=index % 7 == 2,
                )
            )
    # An ambient Message records the conversation and addresses no one.
    messages.append(
        _text(_PER_CHANNEL, _OPERATOR, sender=_AMBIENT).model_copy(
            update={"addressing": MessageAddressing.AMBIENT}
        )
    )
    side_cursor = next(
        order
        for order, message in enumerate(messages)
        if message.message_id == MessageId(f"{_SIDE}-10")
    )
    members = (context_endpoint(_CONTEXT), dashboard_endpoint(_CONTEXT))
    return complete_communication(
        messages=messages,
        endpoints=members,
        channels=tuple(
            ChannelProjection(
                definition=ChannelDefinition(
                    channel_id=channel_id, name=ChannelName(str(channel_id))
                ),
                created_at=OccurredAt(0.0),
            )
            for channel_id in (_OPERATOR, _SIDE)
        ),
        memberships=tuple(
            ChannelMembership(channel_id=channel_id, endpoint_id=member)
            for channel_id in (_OPERATOR, _SIDE)
            for member in (_AGENT, _READER)
        ),
        channel_read_cursors=(
            ChannelReadCursor(
                channel_id=_SIDE,
                reader_endpoint_id=_READER,
                through_message_id=MessageId(f"{_SIDE}-10"),
                through_index=side_cursor,
            ),
        ),
    )


def _store(path: Path, communication: CommunicationState) -> None:
    connection = sqlite3.connect(path)
    with connection:
        connection.execute(
            "CREATE TABLE actor_state_root "
            "(singleton INTEGER PRIMARY KEY, scope TEXT, owner_id TEXT)"
        )
        connection.execute(
            "INSERT INTO actor_state_root VALUES (1, 'context', ?)", (_CONTEXT,)
        )
        connection.execute(
            "CREATE TABLE actor_state_record (partition TEXT, record_key TEXT, "
            "ordinal INTEGER, payload_json TEXT, payload_sha256 TEXT, "
            "last_changed_position INTEGER, PRIMARY KEY (partition, record_key))"
        )
        for order, message in enumerate(communication.all_messages()):
            record = ActorStateRecordValue.capture(
                partition=MESSAGE_PARTITION,
                record_key=actor_state_record_key(str(message.message_id)),
                ordinal=order,
                payload=message,
            )
            connection.execute(
                "INSERT INTO actor_state_record VALUES (?, ?, ?, ?, ?, 1)",
                (
                    MESSAGE_PARTITION.value,
                    str(record.record_key),
                    order,
                    pack_record_payload(str(record.payload_json)),
                    str(record.payload_sha256),
                ),
            )
        rebuild_message_index_on(connection)
    connection.close()


def _facts(
    queries: StoredMessageQueries, communication: CommunicationState
) -> tuple[ChannelAttentionFacts, ...]:
    """What `stored_attention_facts` asks the store, for these readers."""

    through = {
        cursor.channel_id: cursor.through_index
        for cursor in communication.channel_read_cursors
        if cursor.reader_endpoint_id in _READERS
    }
    facts = []
    for channel_id in (_OPERATOR, _SIDE):
        tally = queries.channel_tally(channel_id)
        assert tally.first_order is not None
        facts.append(
            ChannelAttentionFacts(
                channel_id=channel_id,
                first_order=tally.first_order,
                unread=queries.unread(
                    channel_id, after=through.get(channel_id, -1), readers=_READERS
                ),
                open_requests=queries.open_requests(channel_id),
            )
        )
    return tuple(facts)


@pytest.fixture
def stored(tmp_path: Path) -> tuple[Path, CommunicationState]:
    communication = _complete()
    path = tmp_path / "context.db"
    _store(path, communication)
    return path, communication


def _read(path: Path, through: int, read):
    return read_stored_messages(path, owner_id=_CONTEXT, through=through, read=read)


def test_attention_from_the_store_equals_the_complete_state(
    stored: tuple[Path, CommunicationState],
) -> None:
    path, communication = stored
    count = len(communication.all_messages())
    facts = _read(path, count, lambda queries: _facts(queries, communication))
    unanswerable = frozenset({(ContextId(_CONTEXT), RunId("run-1"))})
    for runs in (frozenset(), unanswerable):
        assert stored_attention_by_channel(
            facts, unanswerable_runs=runs
        ) == attention_by_channel(communication, _READERS, unanswerable_runs=runs)
    pending = pending_requests_for_reader(
        communication, _READERS, unanswerable_runs=frozenset()
    )
    assert [message.message_id for message in pending] == [
        MessageId("open-card"),
        MessageId("open-run-card"),
    ]
    assert stored_pending_requests(facts) == pending
    assert stored_unread_alerts(facts) == unread_alerts_for_reader(
        communication, _READERS
    )
    # The Channel without a cursor counts every Message the reader did not send.
    by_channel = {fact.channel_id: fact for fact in facts}
    assert by_channel[_OPERATOR].unread.count > RECENT_MESSAGES_PER_CHANNEL
    owners = _read(
        path,
        count,
        lambda queries: queries.request_owners(
            frozenset({(ContextId(_CONTEXT), RunId("run-1"))})
        ),
    )
    assert [owner.message_id for owner in owners] == [
        MessageId("answered-card"),
        MessageId("open-run-card"),
    ]


def test_deliveries_replies_and_pages_from_the_store_equal_the_complete_state(
    stored: tuple[Path, CommunicationState],
) -> None:
    path, communication = stored
    count = len(communication.all_messages())
    read_through = {
        cursor.channel_id: cursor.through_index
        for cursor in communication.channel_read_cursors
    }
    sent = _read(
        path,
        count,
        lambda queries: queries.sent_by(
            frozenset({_OPERATOR, _SIDE}),
            frozenset({_AGENT}),
            kinds=frozenset((MessageContentKind.TEXT, MessageContentKind.MEDIA)),
            limit=DELIVERY_ENTRY_BOUND + 1,
        ),
    )
    assert stored_delivered_messages(
        sent, _READERS, read_through=read_through
    ) == delivered_messages_for_reader(
        communication, _READERS, owner=ContextId(_CONTEXT)
    )
    for channel_id in (_OPERATOR, _SIDE):
        edges = _read(path, count, methodcaller("reply_edges", channel_id))
        assert stored_reply_counts(edges) == reply_descendant_counts(
            communication, channel_id
        )
        anchor = MessageId(f"{channel_id}-4")
        thread = reply_thread_for_channel(communication, channel_id, anchor, limit=1)
        answer = stored_reply_thread(edges, anchor, limit=1)
        assert answer.root == thread.root.message_id
        assert answer.replies == tuple(reply.message_id for reply in thread.replies)
        assert (answer.has_more, answer.next_cursor) == (
            thread.has_more,
            thread.next_cursor,
        )
        for sender, kind in (
            (None, None),
            (_READER, None),
            (None, MessageContentKind.TEXT),
        ):
            before = None
            while True:
                page = messages_for_channel(
                    communication,
                    channel_id,
                    limit=6,
                    before_message_id=None
                    if before is None
                    else before.message.message_id,
                    sender_endpoint_id=sender,
                    content_kind=kind,
                )
                rows = _read(
                    path,
                    count,
                    methodcaller(
                        "channel_page",
                        channel_id,
                        before=None if before is None else before.order,
                        limit=7,
                        sender=sender,
                        kind=kind,
                    ),
                )
                assert tuple(row.message for row in rows[:6]) == page.messages
                assert (len(rows) > 6) is page.has_more
                if not page.has_more:
                    break
                before = rows[5]
    responses = _read(
        path, count, lambda queries: queries.responses_to((MessageId("answered-card"),))
    )
    assert [stored.message.message_id for stored in responses.values()] == [
        MessageId("answer")
    ]


def test_store_walks_are_bounded_by_the_state_they_serve(
    stored: tuple[Path, CommunicationState],
) -> None:
    path, communication = stored
    messages = communication.all_messages()
    walked = []
    after = -1
    while page := _read(
        path,
        len(messages),
        methodcaller(
            "page", after=after, limit=9, channel_ids=None, with_attachments=False
        ),
    ):
        walked.extend(page)
        after = page[-1].order
    assert tuple(item.message for item in walked) == messages
    # A state that knows fewer Messages is answered as it would answer.
    known = 10
    assert _read(
        path,
        known,
        lambda queries: queries.channel_tally(_SIDE).message_count,
    ) == sum(1 for message in messages[:known] if message.channel_id == _SIDE)
    found = _read(
        path, known, lambda queries: queries.by_id(m.message_id for m in messages)
    )
    assert sorted(item.order for item in found.values()) == list(range(known))
    with pytest.raises(ValueError, match="not this Context's"):
        read_stored_messages(
            path, owner_id="context-2", through=known, read=lambda queries: None
        )


def test_a_message_read_by_id_is_held_with_its_request_and_response(
    stored: tuple[Path, CommunicationState],
) -> None:
    path, communication = stored
    view = held_communication(communication, pins=frozenset())
    request, response = MessageId("answered-card"), MessageId("answer")
    complete = communication_index(communication)
    assert complete.response_for(request) is not None
    assert not view.holds_message(request)
    assert not view.holds_message(response)

    # A view given only the Message read by id loses the request's response.
    (order,) = (
        index
        for index, message in enumerate(communication.all_messages())
        if message.message_id == request
    )
    alone = view.with_read_message(communication.find_message(request), order)
    assert communication_index(alone).response_for(request) is None

    for read_id in (request, response):
        held = read_held_message(path, owner_id=_CONTEXT, message_id=read_id)
        assert {message.message_id for message in held.values()} == {
            request,
            response,
        }
        joined = view
        for at, message in sorted(held.items()):
            joined = joined.with_read_message(message, at)
        assert communication_index(joined).response_for(
            request
        ) == complete.response_for(request)
    # A reply is held with its reply parents up to the root.
    reply = MessageId(f"{_SIDE}-4")
    held = read_held_message(path, owner_id=_CONTEXT, message_id=reply)
    assert {message.message_id for message in held.values()} == {
        reply,
        MessageId(f"{_SIDE}-3"),
        MessageId(f"{_SIDE}-2"),
    }
    assert (
        read_held_message(path, owner_id=_CONTEXT, message_id=MessageId("none")) == {}
    )


def test_whether_a_person_wrote_reads_as_the_complete_state_says(
    stored: tuple[Path, CommunicationState],
) -> None:
    """The opening receipt asks the store whether a person wrote to the agent."""

    path, communication = stored
    messages = communication.all_messages()
    for senders in (
        frozenset({_READER}),
        frozenset({_AGENT}),
        frozenset({_AMBIENT}),
        frozenset(),
    ):
        assert _read(
            path, len(messages), methodcaller("any_directed_text", senders)
        ) == any(
            message.sender_endpoint_id in senders
            and message.addressing is MessageAddressing.DIRECTED
            and isinstance(message.content, TextMessageContent)
            for message in messages
        )
