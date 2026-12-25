"""A current view holds recent, unread and named Messages, and refuses the rest."""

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
from perdura.kernel.communication.channel_records import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.communication.messages import (
    CHANNEL_CREATED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
    READ_CURSOR_ADVANCED,
    ChannelCreated,
    EndpointRegistered,
    MemberAdded,
    MessagePosted,
    ReadCursorAdvanced,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.context.held_messages import (
    RECENT_MESSAGES_PER_CHANNEL,
    held_communication,
)
from perdura.kernel.context.history_not_loaded import (
    ContextHistoryNotLoaded,
    MessageNotLoaded,
)
from perdura.primitive.identities import (
    ChannelId,
    EndpointId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel

_CHANNEL = ChannelId("channel-1")
_OTHER = ChannelId("channel-2")
_SENDER = context_endpoint_id("context-1")
_READER = dashboard_endpoint_id("context-1")


def _message(
    message_id: str,
    name: MessageName,
    data: BaseModel,
    *,
    reply_to: str | None = None,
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


def _post(
    message_id: str, channel_id: ChannelId, *, reply_to: str | None = None
) -> Message:
    return _message(
        message_id,
        MESSAGE_POSTED,
        MessagePosted(
            origin=None,
            channel_id=channel_id,
            sender_endpoint_id=_SENDER,
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=message_id),
            attachments=(),
        ),
        reply_to=reply_to,
    )


def _read(through: str, reader: EndpointId = _READER) -> Message:
    return _message(
        f"read-{through}-{reader}",
        READ_CURSOR_ADVANCED,
        ReadCursorAdvanced(
            channel_id=_CHANNEL,
            reader_endpoint_id=reader,
            through_message_id=MessageId(through),
        ),
    )


def _complete(*messages: Message) -> CommunicationState:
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
        *(
            _message(
                f"c-{channel_id}",
                CHANNEL_CREATED,
                ChannelCreated(
                    channel=ChannelDefinition(channel_id=channel_id, name="c")
                ),
            )
            for channel_id in (_CHANNEL, _OTHER)
        ),
        *(
            _message(
                f"m-{channel_id}-{endpoint}",
                MEMBER_ADDED,
                MemberAdded(channel_id=channel_id, endpoint_id=endpoint),
            )
            for channel_id in (_CHANNEL, _OTHER)
            for endpoint in (_SENDER, _READER)
        ),
        *messages,
    ):
        state = reduce_communication(state, message)
    return state


def _ids(state: CommunicationState) -> list[str]:
    return [str(message.message_id) for message in state.messages]


def test_a_current_view_holds_each_channels_recent_messages() -> None:
    complete = _complete(
        *(_post(f"a{index}", _CHANNEL) for index in range(50)),
        *(_post(f"b{index}", _OTHER) for index in range(3)),
    )
    view = held_communication(complete, frozenset())

    assert not view.is_complete
    assert _ids(view) == [
        *(f"a{index}" for index in range(50 - RECENT_MESSAGES_PER_CHANNEL, 50)),
        "b0",
        "b1",
        "b2",
    ]
    assert view.message_count == 53
    assert view.latest_message() == complete.all_messages()[-1]
    assert view.message_order(MessageId("a49")) == 49


def test_a_current_view_holds_every_unread_message_and_named_ones() -> None:
    complete = _complete(
        *(_post(f"a{index}", _CHANNEL) for index in range(60)),
        _read("a9"),
    )
    view = held_communication(complete, frozenset({MessageId("a2")}))

    assert _ids(view) == ["a2", *(f"a{index}" for index in range(10, 60))]
    assert view.holds_message(MessageId("a2"))
    assert view.channel_read_cursors[0].through_index == 9


def test_what_a_reader_sent_after_its_cursor_is_not_unread_to_it() -> None:
    complete = _complete(
        *(_post(f"a{index}", _CHANNEL) for index in range(60)),
        _read("a9", _SENDER),
    )
    view = held_communication(complete, frozenset())

    assert _ids(view) == [f"a{index}" for index in range(40, 60)]


def test_a_current_view_follows_reply_parents_to_the_root() -> None:
    complete = _complete(
        _post("root", _CHANNEL),
        _post("middle", _CHANNEL, reply_to="root"),
        *(_post(f"a{index}", _CHANNEL) for index in range(40)),
        _post("leaf", _CHANNEL, reply_to="middle"),
    )
    view = held_communication(complete, frozenset())

    assert _ids(view)[:2] == ["root", "middle"]
    assert view.find_message(MessageId("root")) is not None


def test_a_current_view_asks_the_store_about_what_it_does_not_hold() -> None:
    complete = _complete(*(_post(f"a{index}", _CHANNEL) for index in range(30)))
    view = held_communication(complete, frozenset())

    # The view knows how many Messages are stored, not their identities.
    assert view.message_count == 30
    with pytest.raises(MessageNotLoaded):
        view.find_message(MessageId("a0"))
    with pytest.raises(MessageNotLoaded):
        view.find_message(MessageId("missing"))
    with pytest.raises(ContextHistoryNotLoaded):
        view.all_messages()
    # Posting needs to know the identity is new; the store answers it.
    with pytest.raises(MessageNotLoaded):
        reduce_communication(view, _post("late", _CHANNEL))
    answered = view.with_absent_message(MessageId("late"))
    assert answered.find_message(MessageId("late")) is None
    assert not answered.stores_message(MessageId("late"))

    posted = reduce_communication(answered, _post("late", _CHANNEL))

    assert posted.message_count == 31
    assert posted.holds_message(MessageId("late"))
    assert posted.message_order(MessageId("late")) == 30


def test_a_message_read_by_id_joins_the_view_in_order() -> None:
    complete = _complete(*(_post(f"a{index}", _CHANNEL) for index in range(30)))
    view = held_communication(complete, frozenset())
    old = complete.all_messages()[3]

    read = view.with_read_message(old, 3)

    assert read.find_message(MessageId("a3")) == old
    assert _ids(read)[0] == "a3"
    assert read.without_read_messages() == view
    assert held_communication(complete, frozenset()) == view
