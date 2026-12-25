"""Threads, unread Messages and alerts of a Channel, asked of its rows."""

from collections.abc import Iterable

import pytest
from helpers.context_store import CONTEXT
from helpers.conversation_rows import (
    agent_endpoint,
    channel_rows,
    endpoint_row,
    im_endpoint,
)
from helpers.held_contexts import HeldContext
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.abi.plugin.interaction_protocol import (
    ConfirmationRequest,
    InteractionIntent,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.channel_reads import (
    CommunicationQueryError,
    channel_messages,
    reply_count,
    reply_thread,
    unread_alerts,
    unread_messages,
)
from perdura.kernel.communication.channel_rows import advance_read_cursor
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.pending_requests import unanswered_requests
from perdura.kernel.communication.read_cursor_commands import (
    AdvanceChannelReadCursor,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.rows import MESSAGE
from perdura.primitive.identities import ChannelId, MessageId, OccurredAt

_CONTEXT = CONTEXT
_AGENT = context_endpoint_id(_CONTEXT)
_READER = dashboard_endpoint_id(_CONTEXT)
_READERS = frozenset({_READER})
_FIRST, _SECOND = ChannelId("first"), ChannelId("second")


def _post(
    name: str,
    channel: ChannelId = _FIRST,
    *,
    reply_to: str | None = None,
    alert: bool = False,
    own: bool = False,
    asks: bool = False,
) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId(name),
        channel_id=channel,
        sender_endpoint_id=_READER if own else _AGENT,
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=None,
            request=ConfirmationRequest(
                intent=InteractionIntent.CONFIRMATION, title="Confirm", body="Confirm?"
            ),
        )
        if asks
        else TextMessageContent(kind=MessageContentKind.TEXT, text=name),
        attachments=(),
        reply_to=None if reply_to is None else MessageId(reply_to),
        # Every Message at one moment: their order is the order they were posted.
        occurred_at=OccurredAt(10),
        origin=None,
        alert=alert,
    )


def _rows(
    *messages: PostedCommunicationMessage,
    read: str | None = None,
    shown: tuple[ChannelId, ...] = (_FIRST, _SECOND),
) -> HeldContext:
    """The rows of these Messages, read by the person through `read`."""

    held = HeldContext(
        ContextRecord(
            context_id=_CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="",
        )
    )
    held.write(
        lambda tx: tx.put(
            endpoint_row(agent_endpoint(_CONTEXT)),
            endpoint_row(im_endpoint(_READER, "dashboard", "default", str(_CONTEXT))),
            *channel_rows(_FIRST, *((_READER,) if _FIRST in shown else ())),
            *channel_rows(_SECOND, *((_READER,) if _SECOND in shown else ())),
            *messages,
        )
    )
    if read is not None:
        channel = next(item.channel_id for item in messages if item.message_id == read)
        held.write(
            lambda tx: advance_read_cursor(
                tx,
                AdvanceChannelReadCursor(
                    channel_id=channel,
                    reader_endpoint_id=_READER,
                    through_message_id=MessageId(read),
                    message_id=MessageId("read"),
                    occurred_at=OccurredAt(11),
                ),
            )
        )
    return held


def _names(messages: Iterable[PostedCommunicationMessage]) -> list[str]:
    return [str(message.message_id) for message in messages]


def _unread(rows: HeldContext, channel: ChannelId) -> tuple[int, str | None]:
    def asked(held):
        cards = tuple(
            (number, card)
            for card in unanswered_requests(held)
            if (number := held.number(MESSAGE, str(card.message_id))) is not None
        )
        return unread_messages(held, channel, _READERS, cards)

    return tuple(rows.ask(asked))


def test_a_thread_is_the_same_from_every_reply_and_pages_oldest_first() -> None:
    rows = _rows(
        _post("root"),
        _post("elsewhere", _SECOND),
        _post("reply-1", reply_to="root"),
        _post("reply-2", reply_to="reply-1"),
        _post("other"),
        _post("reply-3", reply_to="root"),
        _post("reply-4", reply_to="reply-2"),
    )

    def thread(anchor: str, limit: int, cursor: MessageId | None = None):
        return rows.ask(
            lambda held: reply_thread(
                held, _FIRST, MessageId(anchor), limit=limit, cursor=cursor
            )
        )

    for anchor in ("root", "reply-1", "reply-4"):
        whole = thread(anchor, 50)
        assert whole.root.message_id == "root"
        assert _names(whole.replies.messages) == [f"reply-{n}" for n in range(1, 5)]
        assert whole.replies.next_cursor is None
    first = thread("root", 2).replies
    assert (_names(first.messages), first.has_more) == (["reply-1", "reply-2"], True)
    rest = thread("root", 2, first.next_cursor).replies
    assert (_names(rest.messages), rest.has_more) == (["reply-3", "reply-4"], False)
    assert rows.ask(lambda held: reply_count(held, MessageId("root"))) == 4
    for cursor in ("elsewhere", "other"):
        with pytest.raises(CommunicationQueryError):
            thread("root", 2, MessageId(cursor))
    with pytest.raises(CommunicationQueryError):
        thread("elsewhere", 2)
    for cursor in ("missing", "elsewhere"):
        with pytest.raises(CommunicationQueryError):
            rows.ask(
                lambda held, cursor=cursor: channel_messages(
                    held, _FIRST, limit=2, cursor=MessageId(cursor)
                )
            )


@given(st.lists(st.integers(min_value=0, max_value=11), min_size=1, max_size=12))
def test_a_thread_holds_each_direct_and_indirect_reply_once(parents: list[int]) -> None:
    # Message n+1 answers one of the Messages before it, or none.
    answers = [parent % (index + 2) - 1 for index, parent in enumerate(parents)]
    rows = _rows(
        _post("m0"),
        *(
            _post(f"m{index}", reply_to=None if parent < 0 else f"m{parent}")
            for index, parent in enumerate(answers, 1)
        ),
    )

    def root(index: int) -> int:
        while index and answers[index - 1] >= 0:
            index = answers[index - 1]
        return index

    for anchor in range(len(parents) + 1):
        thread = rows.ask(
            lambda held, anchor=anchor: reply_thread(
                held, _FIRST, MessageId(f"m{anchor}"), limit=50
            )
        )
        assert thread.root.message_id == f"m{root(anchor)}"
        assert _names(thread.replies.messages) == [
            f"m{index}"
            for index in range(len(parents) + 1)
            if root(index) == root(anchor) and index != root(anchor)
        ]


def test_unread_messages_start_after_the_cursor_and_leave_out_cards_and_own_posts() -> (
    None
):
    posts = (
        _post("own-0", own=True),
        _post("news-1"),
        _post("aside", _SECOND),
        _post("card", asks=True),
        _post("news-2"),
        _post("own-3", own=True),
        _post("news-4"),
    )

    nothing_read = _rows(*posts)
    assert _unread(nothing_read, _FIRST) == (3, "news-1")
    assert _unread(nothing_read, _SECOND) == (1, "aside")
    assert _names(nothing_read.ask(unanswered_requests)) == ["card"]
    some_read = _rows(*posts, read="card")
    assert _unread(some_read, _FIRST) == (2, "news-2")
    # Reading one Channel leaves the other, and answers no card.
    all_read = _rows(*posts, read="news-4")
    assert _unread(all_read, _FIRST) == (0, None)
    assert _unread(all_read, _SECOND) == (1, "aside")
    assert _names(all_read.ask(unanswered_requests)) == ["card"]


def test_an_alert_needs_the_person_until_their_cursor_covers_it() -> None:
    posts = (
        _post("alert-0", alert=True),
        _post("plain"),
        _post("alert-2", alert=True),
        _post("own", own=True, alert=True),
    )

    def alerts(rows: HeldContext) -> list[str]:
        return _names(rows.ask(lambda held: unread_alerts(held, _READERS)))

    assert alerts(_rows(*posts)) == ["alert-0", "alert-2"]
    assert alerts(_rows(*posts, read="alert-0")) == ["alert-2"]
    assert alerts(_rows(*posts, read="alert-2")) == []
    # A Channel the person is not in alerts nobody.
    assert alerts(_rows(*posts, shown=(_SECOND,))) == []
