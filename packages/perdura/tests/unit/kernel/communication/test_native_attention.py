"""Attention respects exact Context/Run ownership and canonical reader membership."""

from helpers.communication_state import complete_communication
from perdura.abi.plugin.endpoint import context_endpoint_id, im_session_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.kernel.communication.attention_queries import (
    attention_summary,
    pending_requests_for_reader,
    unread_alerts_for_reader,
)
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    ChannelReadCursor,
    CommunicationState,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
)


def test_same_run_text_in_another_context_is_not_an_ended_request() -> None:
    reader = im_session_endpoint_id("dashboard", "operator", "current")
    channel = ChannelId("parent-agent")
    run_id = RunId("same-opaque-run")
    messages = tuple(
        PostedCommunicationMessage(
            message_id=MessageId(f"request-{index}"),
            channel_id=channel,
            sender_endpoint_id=context_endpoint_id("agent"),
            content=InteractionRequestContent(
                kind=MessageContentKind.INTERACTION_REQUEST,
                context_id=ContextId(owner),
                run_id=run_id,
                request=ConfirmationRequest(
                    intent=InteractionIntent.CONFIRMATION,
                    title="Confirm completion",
                    body="Review the result.",
                ),
            ),
            attachments=(),
            reply_to=None,
            occurred_at=OccurredAt(index),
            origin=None,
        )
        for index, owner in enumerate(("parent", "child"), start=1)
    )
    state = complete_communication(
        memberships=(ChannelMembership(channel_id=channel, endpoint_id=reader),),
        messages=messages,
    )
    ended = frozenset({(ContextId("parent"), run_id)})
    pending = pending_requests_for_reader(
        state, frozenset({reader}), unanswerable_runs=ended
    )
    assert pending == (messages[1],)
    assert attention_summary(
        state, reader, unanswerable_runs=ended
    ).pending_request_count == len(pending)
    assert (
        pending_requests_for_reader(
            state,
            frozenset({im_session_endpoint_id("dashboard", "other", "current")}),
            unanswerable_runs=ended,
        )
        == ()
    )


def test_attention_uses_canonical_cursor_and_never_marks_the_readers_own_posts_unread() -> (
    None
):
    reader = im_session_endpoint_id("dashboard", "operator", "current")
    channel = ChannelId("operator-channel")
    messages = tuple(
        PostedCommunicationMessage(
            message_id=MessageId(f"information-{index}"),
            channel_id=channel,
            sender_endpoint_id=reader
            if index in (0, 3)
            else context_endpoint_id("agent"),
            content=TextMessageContent(
                kind=MessageContentKind.TEXT, text=f"Update {index}"
            ),
            attachments=(),
            reply_to=None,
            occurred_at=OccurredAt(index),
            origin=None,
        )
        for index in range(4)
    )
    state = complete_communication(
        memberships=(ChannelMembership(channel_id=channel, endpoint_id=reader),),
        messages=messages,
        channel_read_cursors=(
            ChannelReadCursor(
                channel_id=channel,
                reader_endpoint_id=reader,
                through_message_id=messages[1].message_id,
                through_index=1,
            ),
        ),
    )
    summary = attention_summary(state, reader, unanswerable_runs=frozenset())
    assert summary.unread_info_message_count == 1
    assert summary.first_unread_info_message_id == messages[2].message_id
    assert summary.pending_request_count == 0
    assert summary.first_pending_request_message_id is None
    seen = state.model_copy(
        update={
            "channel_read_cursors": (
                ChannelReadCursor(
                    channel_id=channel,
                    reader_endpoint_id=reader,
                    through_message_id=messages[-1].message_id,
                    through_index=3,
                ),
            )
        }
    )
    empty = attention_summary(seen, reader, unanswerable_runs=frozenset())
    assert empty.unread_info_message_count == 0
    assert empty.first_unread_info_message_id is None


def test_an_alert_needs_the_reader_until_their_cursor_covers_it() -> None:
    reader = im_session_endpoint_id("dashboard", "operator", "current")
    channel = ChannelId("operator-channel")
    messages = tuple(
        PostedCommunicationMessage(
            message_id=MessageId(f"message-{index}"),
            channel_id=channel,
            sender_endpoint_id=reader if index == 3 else context_endpoint_id("agent"),
            content=TextMessageContent(
                kind=MessageContentKind.TEXT, text=f"News {index}"
            ),
            attachments=(),
            reply_to=None,
            occurred_at=OccurredAt(index),
            origin=None,
            alert=index != 1,
        )
        for index in range(4)
    )

    def read_through(index: int | None) -> CommunicationState:
        return complete_communication(
            memberships=(ChannelMembership(channel_id=channel, endpoint_id=reader),),
            messages=messages,
            channel_read_cursors=()
            if index is None
            else (
                ChannelReadCursor(
                    channel_id=channel,
                    reader_endpoint_id=reader,
                    through_message_id=messages[index].message_id,
                    through_index=index,
                ),
            ),
        )

    # The reader's own post and an ordinary Message are not alerts for them.
    assert unread_alerts_for_reader(read_through(None), frozenset({reader})) == (
        messages[0],
        messages[2],
    )
    assert unread_alerts_for_reader(read_through(0), frozenset({reader})) == (
        messages[2],
    )
    assert unread_alerts_for_reader(read_through(2), frozenset({reader})) == ()
    other = im_session_endpoint_id("dashboard", "other", "current")
    assert unread_alerts_for_reader(read_through(None), frozenset({other})) == ()
