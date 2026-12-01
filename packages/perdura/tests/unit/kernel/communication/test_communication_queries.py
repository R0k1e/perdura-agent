from __future__ import annotations

import pytest
from helpers.communication_state import context_endpoint, dashboard_endpoint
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
from perdura.abi.plugin.endpoint import (
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalRequest,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.communication.attention_queries import (
    attention_by_channel,
    attention_summary,
)
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.messages import (
    CHANNEL_CLOSED,
    CHANNEL_CREATED,
    ENDPOINT_REGISTERED,
    MEMBER_ADDED,
    READ_CURSOR_ADVANCED,
    ChannelClosed,
    ChannelCreated,
    EndpointRegistered,
    MemberAdded,
    MessagePosted,
    ReadCursorAdvanced,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    InteractionRequestContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import (
    ChannelHistoryResolution,
    CommunicationQueryError,
    channel_by_id,
    channel_summary,
    context_channels,
    context_communication_summary,
    context_operator_channel,
    latest_readable_message,
    members_for_channel,
    message_by_id,
    messages_for_channel,
    open_channels,
    resolve_channel_history,
    withheld_channel_history,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.communication.reply_queries import (
    CommunicationReplyThreadPage,
    reply_thread_for_channel,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
)
from pydantic import BaseModel


def _message(
    message_id: str,
    name: MessageName,
    payload: BaseModel,
    *,
    at: float,
    reply_to: MessageId | None = None,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId(message_id),
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("communication-query-test"),
            ),
            at=OccurredAt(at),
            reply_to=reply_to,
        ),
        data=payload,
    )


def _state() -> tuple[CommunicationState, ChannelId, ChannelId]:
    context_id = ContextId("context-1")
    sender = context_endpoint_id(context_id)
    reader = dashboard_endpoint_id(context_id)
    primary = operator_channel_id(context_id)
    secondary = ChannelId("secondary")
    facts = (
        _message(
            "endpoint-task",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=context_endpoint(str(context_id), at=1.0).endpoint
            ),
            at=1.0,
        ),
        _message(
            "endpoint-reader",
            ENDPOINT_REGISTERED,
            EndpointRegistered(
                endpoint=dashboard_endpoint(str(context_id), at=2.0).endpoint
            ),
            at=2.0,
        ),
        _message(
            "channel-primary",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(
                    channel_id=primary,
                    name="Primary",
                )
            ),
            at=3.0,
        ),
        _message(
            "channel-secondary",
            CHANNEL_CREATED,
            ChannelCreated(
                channel=ChannelDefinition(
                    channel_id=secondary,
                    name="System",
                )
            ),
            at=4.0,
        ),
        _message(
            "member-primary-task",
            MEMBER_ADDED,
            MemberAdded(channel_id=primary, endpoint_id=sender),
            at=5.0,
        ),
        _message(
            "member-primary-reader",
            MEMBER_ADDED,
            MemberAdded(channel_id=primary, endpoint_id=reader),
            at=6.0,
        ),
        _message(
            "member-secondary-task",
            MEMBER_ADDED,
            MemberAdded(channel_id=secondary, endpoint_id=sender),
            at=7.0,
        ),
        _message(
            "primary-1",
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=primary,
                sender_endpoint_id=sender,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT,
                    text="first",
                ),
                attachments=(),
            ),
            at=10.0,
        ),
        _message(
            "secondary-1",
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=secondary,
                sender_endpoint_id=sender,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT,
                    text="other",
                ),
                attachments=(),
            ),
            at=10.0,
        ),
        _message(
            "primary-2",
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=primary,
                sender_endpoint_id=sender,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT,
                    text="second",
                ),
                attachments=(),
            ),
            at=10.0,
        ),
        _message(
            "primary-3",
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=primary,
                sender_endpoint_id=sender,
                content=TextMessageContent(
                    kind=MessageContentKind.TEXT,
                    text="third",
                ),
                attachments=(),
            ),
            at=10.0,
        ),
    )
    state = CommunicationState()
    for fact in facts:
        state = reduce_communication(state, fact)
    return state, primary, secondary


def test_lookup_context_channel_open_channels_and_members_are_pure_state_queries() -> (
    None
):
    state, primary, secondary = _state()

    assert channel_by_id(state, primary) == state.channel(primary)
    assert channel_by_id(state, ChannelId("missing")) is None
    assert message_by_id(state, MessageId("primary-2")) is not None
    assert message_by_id(state, MessageId("missing")) is None
    # The Context is in both Channels; only one of them holds its operator, and
    # membership is what tells them apart.
    assert context_operator_channel(state, ContextId("context-1")) == state.channel(
        primary
    )
    assert tuple(
        channel.definition.channel_id
        for channel in context_channels(state, ContextId("context-1"))
    ) == (primary, secondary)
    assert context_operator_channel(state, ContextId("absent-context")) is None
    assert tuple(item.definition.channel_id for item in open_channels(state)) == (
        primary,
        secondary,
    )
    assert tuple(
        member.endpoint.endpoint_id for member in members_for_channel(state, primary)
    ) == (context_endpoint_id("context-1"), dashboard_endpoint_id("context-1"))

    split_operator_membership = state.model_copy(
        update={
            "memberships": tuple(
                membership
                for membership in state.memberships
                if not (
                    membership.channel_id == primary
                    and membership.endpoint_id == context_endpoint_id("context-1")
                )
            )
        }
    )
    assert (
        context_operator_channel(split_operator_membership, ContextId("context-1"))
        is None
    )

    closed = reduce_communication(
        state,
        _message(
            "close-secondary",
            CHANNEL_CLOSED,
            ChannelClosed(channel_id=secondary),
            at=11.0,
        ),
    )
    assert tuple(item.definition.channel_id for item in open_channels(closed)) == (
        primary,
    )


def test_message_pagination_uses_canonical_identity_position_not_timestamp() -> None:
    state, primary, _ = _state()

    first_page = messages_for_channel(state, primary, limit=2)
    second_page = messages_for_channel(
        state,
        primary,
        limit=2,
        before_message_id=first_page.next_before_message_id,
    )

    assert tuple(message.message_id for message in first_page.messages) == (
        MessageId("primary-3"),
        MessageId("primary-2"),
    )
    assert first_page.has_more is True
    assert first_page.next_before_message_id == MessageId("primary-2")
    assert tuple(message.message_id for message in second_page.messages) == (
        MessageId("primary-1"),
    )
    assert second_page.has_more is False
    assert second_page.next_before_message_id is None

    with pytest.raises(CommunicationQueryError, match="another Channel"):
        messages_for_channel(
            state,
            primary,
            limit=2,
            before_message_id=MessageId("secondary-1"),
        )


def _reply_state() -> tuple[CommunicationState, ChannelId]:
    state, primary, _secondary = _state()
    sender = context_endpoint_id("context-1")
    replies = (
        ("reply-1", MessageId("primary-1")),
        ("reply-2", MessageId("reply-1")),
        ("reply-3", MessageId("primary-1")),
        ("reply-4", MessageId("reply-2")),
    )
    current = state
    for index, (message_id, parent_id) in enumerate(replies, start=20):
        current = reduce_communication(
            current,
            _message(
                message_id,
                MESSAGE_POSTED,
                MessagePosted(
                    origin=None,
                    channel_id=primary,
                    sender_endpoint_id=sender,
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT,
                        text=message_id,
                    ),
                    attachments=(),
                ),
                at=float(index),
                reply_to=parent_id,
            ),
        )
    return current, primary


def test_reply_thread_resolves_nested_anchor_and_branch_oldest_first() -> None:
    state, primary = _reply_state()

    page = reply_thread_for_channel(
        state,
        primary,
        MessageId("reply-4"),
        limit=50,
    )

    assert isinstance(page, CommunicationReplyThreadPage)
    assert page.root.message_id == MessageId("primary-1")
    assert tuple(message.message_id for message in page.replies) == (
        MessageId("reply-1"),
        MessageId("reply-2"),
        MessageId("reply-3"),
        MessageId("reply-4"),
    )
    assert tuple(message.reply_to for message in page.replies) == (
        MessageId("primary-1"),
        MessageId("reply-1"),
        MessageId("primary-1"),
        MessageId("reply-2"),
    )
    assert page.has_more is False
    assert page.next_cursor is None


@given(
    st.data(),
    st.integers(min_value=1, max_value=12),
)
def test_reply_thread_properties_hold_for_generated_reply_forests(
    data: st.DataObject,
    message_count: int,
) -> None:
    state, primary, _secondary = _state()
    sender = context_endpoint_id("context-1")
    parent_indexes: list[int] = []
    current = state
    for index in range(message_count):
        parent_index = data.draw(st.integers(min_value=-1, max_value=index - 1))
        parent_indexes.append(parent_index)
        parent_id = (
            MessageId("primary-1")
            if parent_index < 0
            else MessageId(f"generated-{parent_index}")
        )
        current = reduce_communication(
            current,
            _message(
                f"generated-{index}",
                MESSAGE_POSTED,
                MessagePosted(
                    origin=None,
                    channel_id=primary,
                    sender_endpoint_id=sender,
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT,
                        text=f"generated-{index}",
                    ),
                    attachments=(),
                ),
                at=float(100 + index),
                reply_to=parent_id,
            ),
        )

    def root_index(index: int) -> int:
        parent_index = parent_indexes[index]
        if parent_index < 0:
            return -1
        return root_index(parent_index)

    full_page = reply_thread_for_channel(
        current,
        primary,
        MessageId("generated-0"),
        limit=message_count + 1,
    )
    assert full_page.root.message_id == MessageId("primary-1")
    expected_ids = tuple(
        MessageId(f"generated-{index}")
        for index in range(message_count)
        if root_index(index) == -1
    )
    assert tuple(message.message_id for message in full_page.replies) == expected_ids
    assert len({message.message_id for message in full_page.replies}) == len(
        expected_ids
    )

    for index in range(message_count):
        anchored = reply_thread_for_channel(
            current,
            primary,
            MessageId(f"generated-{index}"),
            limit=message_count + 1,
        )
        assert anchored.root.message_id == full_page.root.message_id
        assert tuple(message.message_id for message in anchored.replies) == expected_ids


def test_reply_thread_paginates_replies_and_rejects_foreign_cursor() -> None:
    state, primary = _reply_state()

    first = reply_thread_for_channel(state, primary, MessageId("primary-1"), limit=2)
    assert tuple(message.message_id for message in first.replies) == (
        MessageId("reply-1"),
        MessageId("reply-2"),
    )
    assert first.has_more is True
    assert first.next_cursor == MessageId("reply-2")

    second = reply_thread_for_channel(
        state,
        primary,
        MessageId("primary-1"),
        limit=2,
        cursor=first.next_cursor,
    )
    assert tuple(message.message_id for message in second.replies) == (
        MessageId("reply-3"),
        MessageId("reply-4"),
    )
    assert second.has_more is False
    assert second.next_cursor is None

    with pytest.raises(CommunicationQueryError, match="outside this reply thread"):
        reply_thread_for_channel(
            state,
            primary,
            MessageId("primary-1"),
            limit=2,
            cursor=MessageId("secondary-1"),
        )
    with pytest.raises(CommunicationQueryError, match="does not exist"):
        messages_for_channel(
            state,
            primary,
            limit=2,
            before_message_id=MessageId("missing"),
        )


def test_latest_readable_and_summaries_derive_without_a_second_authority() -> None:
    state, primary, secondary = _state()
    reader = dashboard_endpoint_id("context-1")

    assert latest_readable_message(state, primary, reader).message_id == MessageId(
        "primary-3"
    )
    assert latest_readable_message(state, secondary, reader) is None

    primary_summary = channel_summary(state, primary)
    assert primary_summary is not None
    assert primary_summary.message_count == 3
    assert primary_summary.last_message_id == MessageId("primary-3")
    assert len(primary_summary.members) == 2

    context_summary = context_communication_summary(state)
    assert context_summary.channel_count == 2
    assert context_summary.message_count == 4
    assert context_summary.last_message_id == MessageId("primary-3")
    assert tuple(
        summary.channel.definition.channel_id for summary in context_summary.channels
    ) == (primary, secondary)


def test_unread_info_count_counts_unseen_non_request_messages_and_respects_cursor() -> (
    None
):
    state, primary, _secondary = _state()
    reader = dashboard_endpoint_id("context-1")

    # Three TEXT messages are visible to the reader with no cursor and no requests.
    attention = attention_summary(state, reader, unanswerable_runs=frozenset())
    assert attention.unread_info_message_count == 3
    assert attention.first_unread_info_message_id == MessageId("primary-1")
    assert attention.pending_request_count == 0

    seen_through_second = reduce_communication(
        state,
        _message(
            "cursor-primary",
            READ_CURSOR_ADVANCED,
            ReadCursorAdvanced(
                channel_id=primary,
                reader_endpoint_id=reader,
                through_message_id=MessageId("primary-2"),
            ),
            at=20.0,
        ),
    )

    # Only the message posted after the cursor remains unread.
    seen_attention = attention_summary(
        seen_through_second, reader, unanswerable_runs=frozenset()
    )
    assert seen_attention.unread_info_message_count == 1
    assert seen_attention.first_unread_info_message_id == MessageId("primary-3")


def test_pending_request_count_counts_requests_and_excludes_them_from_info() -> None:
    state, primary, _secondary = _state()
    reader = dashboard_endpoint_id("context-1")
    sender = context_endpoint_id("context-1")

    with_request = reduce_communication(
        state,
        _message(
            "request-1",
            MESSAGE_POSTED,
            MessagePosted(
                origin=None,
                channel_id=primary,
                sender_endpoint_id=sender,
                content=InteractionRequestContent(
                    kind=MessageContentKind.INTERACTION_REQUEST,
                    context_id=ContextId("context-1"),
                    run_id=RunId("run-1"),
                    request=ApprovalRequest(
                        goal_epoch=0,
                        intent=InteractionIntent.APPROVAL,
                        title="Approve",
                        permissions=(
                            PermissionRequest(
                                requirements=(
                                    PermissionRequirement(
                                        object=ContextPermissionObject(
                                            instance_id=LOCAL_INSTANCE_ID,
                                            context_id=ContextId("context-1"),
                                        ),
                                        level=PermissionLevel.READ,
                                    ),
                                ),
                                reason="Inspect the participating Context",
                            ),
                        ),
                    ),
                ),
                attachments=(),
            ),
            at=30.0,
        ),
    )

    # The request is pending, and it is not folded into the unread-info count.
    attention = attention_summary(with_request, reader, unanswerable_runs=frozenset())
    assert attention.pending_request_count == 1
    assert attention.first_pending_request_message_id == MessageId("request-1")
    assert attention.unread_info_message_count == 3


def _reader_in_both_channels() -> tuple[CommunicationState, ChannelId, ChannelId]:
    """The base fixture leaves the reader out of `secondary`; attention per channel
    is only observable once one reader can see more than one channel."""

    state, primary, secondary = _state()
    joined = reduce_communication(
        state,
        _message(
            "member-secondary-reader",
            MEMBER_ADDED,
            MemberAdded(
                channel_id=secondary,
                endpoint_id=dashboard_endpoint_id("context-1"),
            ),
            at=8.0,
        ),
    )
    return joined, primary, secondary


def test_attention_per_channel_sums_to_the_reader_total() -> None:
    state, primary, secondary = _reader_in_both_channels()
    reader = dashboard_endpoint_id("context-1")

    by_channel = attention_by_channel(
        state, frozenset({reader}), unanswerable_runs=frozenset()
    )
    total = attention_summary(state, reader, unanswerable_runs=frozenset())

    assert by_channel[primary].unread_info_message_count == 3
    assert by_channel[secondary].unread_info_message_count == 1
    assert total.unread_info_message_count == sum(
        item.unread_info_message_count for item in by_channel.values()
    )
    # The Context-level target stays the earliest across channels, not the earliest of
    # whichever channel happens to be enumerated first.
    assert total.first_unread_info_message_id == MessageId("primary-1")
    assert by_channel[secondary].first_unread_info_message_id == MessageId(
        "secondary-1"
    )


def test_a_read_cursor_clears_one_channel_and_leaves_the_other() -> None:
    state, primary, secondary = _reader_in_both_channels()
    reader = dashboard_endpoint_id("context-1")

    seen_primary = reduce_communication(
        state,
        _message(
            "cursor-primary",
            READ_CURSOR_ADVANCED,
            ReadCursorAdvanced(
                channel_id=primary,
                reader_endpoint_id=reader,
                through_message_id=MessageId("primary-3"),
            ),
            at=21.0,
        ),
    )

    by_channel = attention_by_channel(
        seen_primary, frozenset({reader}), unanswerable_runs=frozenset()
    )
    total = attention_summary(seen_primary, reader, unanswerable_runs=frozenset())

    assert by_channel[primary].unread_info_message_count == 0
    assert by_channel[secondary].unread_info_message_count == 1
    assert total.unread_info_message_count == 1
    assert total.first_unread_info_message_id == MessageId("secondary-1")


@given(
    data=st.data(),
    message_count=st.integers(min_value=0, max_value=12),
)
def test_channel_attention_always_partitions_the_reader_total(
    data: st.DataObject,
    message_count: int,
) -> None:
    """The reader total is the sum of its Channel terms, and each target is the
    earliest Message of its kind in the scope it reports for."""

    state, primary, secondary = _reader_in_both_channels()
    reader = dashboard_endpoint_id("context-1")
    sender = context_endpoint_id("context-1")
    current = state
    for index in range(message_count):
        channel_id = data.draw(st.sampled_from([primary, secondary]))
        current = reduce_communication(
            current,
            _message(
                f"generated-{index}",
                MESSAGE_POSTED,
                MessagePosted(
                    origin=None,
                    channel_id=channel_id,
                    sender_endpoint_id=sender,
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT,
                        text=f"generated-{index}",
                    ),
                    attachments=(),
                ),
                at=float(100 + index),
            ),
        )

    by_channel = attention_by_channel(
        current, frozenset({reader}), unanswerable_runs=frozenset()
    )
    total = attention_summary(current, reader, unanswerable_runs=frozenset())

    assert total.unread_info_message_count == sum(
        item.unread_info_message_count for item in by_channel.values()
    )
    assert total.pending_request_count == sum(
        item.pending_request_count for item in by_channel.values()
    )
    targets = {
        item.first_unread_info_message_id
        for item in by_channel.values()
        if item.first_unread_info_message_id is not None
    }
    if total.unread_info_message_count == 0:
        assert total.first_unread_info_message_id is None
        assert targets == set()
        return
    # The reader-wide target is one of the Channel targets — never a Message that
    # no Channel reported, and never absent while a term is non-empty.
    assert total.first_unread_info_message_id in targets


def test_a_channel_the_reader_cannot_see_reports_no_attention() -> None:
    state, _primary, secondary = _state()
    reader = dashboard_endpoint_id("context-1")

    by_channel = attention_by_channel(
        state, frozenset({reader}), unanswerable_runs=frozenset()
    )

    assert secondary not in by_channel


def test_the_same_channel_pages_its_history_or_the_retained_identities() -> None:
    """One persisted channel, read under both resolutions.

    The Handle method stays. The retrieved page is unchanged. The withdrawn
    page keeps the recorded identities in committed order, including an older
    identity and excluding a later one that shares its occurrence time. No
    recorded identities page nothing, which is not a claim the channel posted
    nothing.
    """

    state, primary, _ = _state()
    retained = frozenset({MessageId("primary-1"), MessageId("primary-3")})

    retrieved = resolve_channel_history(
        state,
        primary,
        limit=2,
        resolution=ChannelHistoryResolution.RETRIEVED,
    )
    withdrawn = resolve_channel_history(
        state,
        primary,
        limit=2,
        resolution=ChannelHistoryResolution.WITHDRAWN,
        retained_message_ids=retained,
    )
    unrecorded = resolve_channel_history(
        state,
        primary,
        limit=2,
        resolution=ChannelHistoryResolution.WITHDRAWN,
    )

    assert tuple(message.message_id for message in retrieved.messages) == (
        MessageId("primary-3"),
        MessageId("primary-2"),
    )
    assert retrieved.has_more is True
    assert retrieved.next_before_message_id == MessageId("primary-2")
    assert tuple(message.content.text for message in withdrawn.messages) == (
        "third",
        "first",
    )
    assert withdrawn.has_more is False
    assert unrecorded.messages == ()
    assert unrecorded.has_more is False


def test_a_retained_thread_pages_the_visible_root_and_refuses_the_rest() -> None:
    """An anchor inside the set does not return an expired root body.

    The visible root is the earliest retained ancestor. A cursor that sits in
    the full thread and outside the set is an admitted-window error. An
    anchor outside the set is refused before any body is returned.
    """

    state, primary = _reply_state()
    retained = frozenset({MessageId("reply-2"), MessageId("reply-4")})

    page = reply_thread_for_channel(
        state,
        primary,
        MessageId("reply-4"),
        limit=50,
        retained_message_ids=retained,
    )

    assert page.root.message_id == MessageId("reply-2")
    assert tuple(message.message_id for message in page.replies) == (
        MessageId("reply-4"),
    )
    assert "first" not in str(page.root.content)
    with pytest.raises(CommunicationQueryError, match="admitted window") as anchor:
        reply_thread_for_channel(
            state,
            primary,
            MessageId("reply-1"),
            limit=50,
            retained_message_ids=retained,
        )
    assert "first" not in str(anchor.value)
    with pytest.raises(CommunicationQueryError, match="admitted window") as cursor:
        reply_thread_for_channel(
            state,
            primary,
            MessageId("reply-4"),
            limit=50,
            cursor=MessageId("reply-1"),
            retained_message_ids=retained,
        )
    assert "outside this reply thread" not in str(cursor.value)
    assert "first" not in str(cursor.value)


def test_the_retrieved_resolution_is_the_query_it_has_always_been() -> None:
    """C3 is byte-identical: the default resolution changes no page at all."""

    state, primary, _ = _state()

    assert resolve_channel_history(state, primary, limit=2) == messages_for_channel(
        state, primary, limit=2
    )


def test_a_withheld_page_still_refuses_a_caller_s_own_error() -> None:
    """An ablation withholds history; it does not swallow a bad request.

    The channel identity and the page bound are validated exactly as the
    retrieved resolution validates them, so a caller that names no channel or
    asks for no rows is told so at either resolution.
    """

    state, primary, _ = _state()

    with pytest.raises(CommunicationQueryError):
        withheld_channel_history(state, ChannelId("absent"), limit=2)
    with pytest.raises(CommunicationQueryError, match="limit must be positive"):
        withheld_channel_history(state, primary, limit=0)


def test_a_withheld_cursor_names_the_window_and_not_the_body() -> None:
    """A cursor outside the retained set is refused without its body.

    The caller-supplied identity may appear in the error. The message body
    does not, and no page is returned.
    """

    state, primary, _secondary = _state()
    retained = frozenset({MessageId("primary-1"), MessageId("primary-3")})

    with pytest.raises(CommunicationQueryError, match="admitted window") as raised:
        resolve_channel_history(
            state,
            primary,
            limit=2,
            before_message_id=MessageId("primary-2"),
            resolution=ChannelHistoryResolution.WITHDRAWN,
            retained_message_ids=retained,
        )

    assert "second" not in str(raised.value)
    with pytest.raises(CommunicationQueryError, match="does not exist"):
        resolve_channel_history(
            state,
            primary,
            limit=2,
            before_message_id=MessageId("missing-cursor"),
            resolution=ChannelHistoryResolution.WITHDRAWN,
            retained_message_ids=retained,
        )
