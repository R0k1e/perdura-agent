from __future__ import annotations

from helpers.context_execution import responsible_descriptor
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.endpoint import context_endpoint_id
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
    CommunicationEndpoint,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import messages_for_channel
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from pydantic import BaseModel


def _message(
    message_id: str,
    name: MessageName,
    payload: BaseModel,
    at: float,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("property-test"),
            ),
            at=OccurredAt(at),
        ),
        data=payload,
    )


def _topology_messages() -> tuple[Message, ...]:
    endpoint_id = context_endpoint_id(ContextId("context"))
    channel_id = ChannelId("channel")
    return (
        _message(
            "endpoint",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=CommunicationEndpoint(
                    endpoint_id=endpoint_id,
                    descriptor=responsible_descriptor(ContextId("context")),
                )
            ),
            0.0,
        ),
        _message(
            "channel",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(
                    channel_id=channel_id,
                    name="default",
                )
            ),
            1.0,
        ),
        _message(
            "member",
            MEMBER_ADDED,
            MemberAdded(channel_id=channel_id, endpoint_id=endpoint_id),
            2.0,
        ),
    )


def _topology() -> tuple[CommunicationState, EndpointId, ChannelId]:
    endpoint_id = context_endpoint_id(ContextId("context"))
    channel_id = ChannelId("channel")
    messages = _topology_messages()
    state = CommunicationState()
    for message in messages:
        state = reduce_communication(state, message)
    return state, endpoint_id, channel_id


@given(st.lists(st.text(min_size=1), min_size=0, max_size=20))
def test_reducing_the_same_message_sequence_is_deterministic(texts: list[str]) -> None:
    initial, endpoint_id, channel_id = _topology()
    messages = tuple(
        _message(
            f"message-{index}",
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=channel_id,
                sender_endpoint_id=endpoint_id,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT,
                    text=text,
                ),
                attachments=(),
            ),
            float(index + 3),
        )
        for index, text in enumerate(texts)
    )
    left = initial
    right = initial
    for message in messages:
        left = reduce_communication(left, message)
        right = reduce_communication(right, message)
    assert left == right


@given(
    st.lists(st.text(min_size=1), min_size=0, max_size=20),
    st.integers(min_value=1, max_value=7),
)
def test_message_id_pagination_partitions_history_without_gaps_or_duplicates(
    texts: list[str],
    page_size: int,
) -> None:
    state, endpoint_id, channel_id = _topology()
    for index, text in enumerate(texts):
        state = reduce_communication(
            state,
            _message(
                f"message-{index}",
                MESSAGE_POSTED,
                MessagePosted(
                    origin=None,
                    channel_id=channel_id,
                    sender_endpoint_id=endpoint_id,
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT,
                        text=text,
                    ),
                    attachments=(),
                ),
                3.0,
            ),
        )

    received: list[MessageId] = []
    before_message_id: MessageId | None = None
    while True:
        page = messages_for_channel(
            state,
            channel_id,
            limit=page_size,
            before_message_id=before_message_id,
        )
        received.extend(message.message_id for message in page.messages)
        if not page.has_more:
            break
        assert page.next_before_message_id is not None
        before_message_id = page.next_before_message_id

    assert received == [
        MessageId(f"message-{index}") for index in reversed(range(len(texts)))
    ]
    assert len(received) == len(set(received))


@given(st.lists(st.text(min_size=1), min_size=2, max_size=20))
def test_replay_of_stale_read_acknowledgements_preserves_the_latest_cursor(
    texts: list[str],
) -> None:
    topology_messages = _topology_messages()
    endpoint_id = context_endpoint_id(ContextId("context"))
    channel_id = ChannelId("channel")
    posted_messages = tuple(
        _message(
            f"message-{index}",
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=channel_id,
                sender_endpoint_id=endpoint_id,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT,
                    text=text,
                ),
                attachments=(),
            ),
            float(index + 3),
        )
        for index, text in enumerate(texts)
    )
    state = CommunicationState()
    for message in (*topology_messages, *posted_messages):
        state = reduce_communication(state, message)

    latest_message_id = MessageId(f"message-{len(texts) - 1}")
    first_message_id = MessageId("message-0")
    latest = _message(
        "cursor-latest",
        READ_CURSOR_ADVANCED,
        ReadCursorAdvanced(
            channel_id=channel_id,
            reader_endpoint_id=endpoint_id,
            through_message_id=latest_message_id,
        ),
        float(len(texts) + 3),
    )
    stale = _message(
        "cursor-stale",
        READ_CURSOR_ADVANCED,
        ReadCursorAdvanced(
            channel_id=channel_id,
            reader_endpoint_id=endpoint_id,
            through_message_id=first_message_id,
        ),
        float(len(texts) + 4),
    )

    advanced = reduce_communication(state, latest)
    reduced = reduce_communication(advanced, stale)

    assert reduced.channel_read_cursors[0].through_message_id == latest_message_id
    replayed = CommunicationState()
    for message in (*topology_messages, *posted_messages, latest, stale):
        replayed = reduce_communication(replayed, message)
    assert replayed == reduced
