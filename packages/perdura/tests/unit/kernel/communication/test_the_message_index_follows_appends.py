"""The Message index is carried over appends and answers each value alone.

Values that hold a prefix of one Message list share one index, each reading it
through its own length. A value built from an older one indexes its own list,
and a validated copy around the same list finds the index already carried.
"""

from __future__ import annotations

import pytest
from helpers.communication_state import context_endpoint, dashboard_endpoint
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.kernel.communication.messages import (
    CHANNEL_CREATED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
    ChannelCreated,
    EndpointRegistered,
    MemberAdded,
    MessagePosted,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    message_index,
    reduce_communication,
)
from perdura.kernel.context.held_messages import held_communication
from perdura.kernel.context.history_not_loaded import MessageNotLoaded
from perdura.primitive.identities import (
    ChannelId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel

_CHANNEL = ChannelId("channel-1")
_SENDER = context_endpoint_id("context-1")
_READER = dashboard_endpoint_id("context-1")


def _message(
    message_id: str, name: MessageName, data: BaseModel, reply_to: str | None = None
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test"),
            ),
            at=OccurredAt(1.0),
            reply_to=None if reply_to is None else MessageId(reply_to),
        ),
        data=data,
    )


def _post(message_id: str, reply_to: str | None = None) -> Message:
    return _message(
        message_id,
        MESSAGE_POSTED,
        MessagePosted(
            origin=None,
            channel_id=_CHANNEL,
            sender_endpoint_id=_SENDER,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=message_id),
            attachments=(),
        ),
        reply_to,
    )


def _posted(*messages: Message) -> CommunicationState:
    state = CommunicationState()
    for message in (
        _message(
            "e1",
            ENDPOINT_REGISTERED,
            EndpointRegistered(endpoint=context_endpoint("context-1").endpoint),
        ),
        _message(
            "e2",
            ENDPOINT_REGISTERED,
            EndpointRegistered(endpoint=dashboard_endpoint("context-1").endpoint),
        ),
        _message(
            "c1",
            CHANNEL_CREATED,
            ChannelCreated(channel=ChannelDefinition(channel_id=_CHANNEL, name="c")),
        ),
        *(
            _message(
                f"m-{endpoint}",
                MEMBER_ADDED,
                MemberAdded(channel_id=_CHANNEL, endpoint_id=endpoint),
            )
            for endpoint in (_SENDER, _READER)
        ),
        *messages,
    ):
        state = reduce_communication(state, message)
    return state


def test_each_value_reads_the_shared_index_through_its_own_length() -> None:
    older = _posted(*(_post(f"a{index}") for index in range(5)))
    message_index(older)
    newer = reduce_communication(older, _post("x", reply_to="a1"))

    assert message_index(newer).ledger is message_index(older).ledger
    assert newer.find_message(MessageId("x")) is not None
    assert older.find_message(MessageId("x")) is None
    assert newer.reply_count(MessageId("a1")) == 1
    assert older.reply_count(MessageId("a1")) == 0
    assert [order for order, _ in older.held_channel_messages_after(_CHANNEL, 2)] == [
        3,
        4,
    ]


def test_a_value_built_from_an_older_one_indexes_its_own_list() -> None:
    older = _posted(*(_post(f"a{index}") for index in range(5)))
    message_index(older)
    first = reduce_communication(older, _post("x"))
    message_index(first)
    second = reduce_communication(older, _post("y"))

    assert first.find_message(MessageId("y")) is None
    assert second.find_message(MessageId("x")) is None
    assert second.find_message(MessageId("y")) is not None
    assert [
        message.message_id
        for _, message in second.held_channel_messages_after(_CHANNEL, 4)
    ] == [MessageId("y")]


def test_a_validated_copy_around_the_same_list_finds_the_carried_index() -> None:
    older = _posted(*(_post(f"a{index}") for index in range(5)))
    message_index(older)
    newer = reduce_communication(older, _post("x"))
    copied = CommunicationState.model_construct(
        set(CommunicationState.model_fields), **dict(newer)
    )

    assert copied is not newer
    assert message_index(copied).ledger is message_index(older).ledger


def test_a_current_view_counts_the_replies_of_the_messages_it_counts() -> None:
    complete = _posted(
        _post("root"),
        *(_post(f"a{index}") for index in range(40)),
        _post("first", reply_to="root"),
        *(_post(f"b{index}") for index in range(40)),
        _post("second", reply_to="root"),
        *(_post(f"c{index}") for index in range(40)),
    )
    counted = held_communication(
        complete, frozenset(), counted=frozenset({MessageId("root")})
    )
    uncounted = held_communication(complete, frozenset({MessageId("root")}))

    assert counted.reply_count(MessageId("root")) == 2
    assert counted.holds_message(MessageId("first"))
    assert counted.holds_message(MessageId("second"))
    assert uncounted.holds_message(MessageId("root"))
    with pytest.raises(MessageNotLoaded):
        uncounted.reply_count(MessageId("root"))
