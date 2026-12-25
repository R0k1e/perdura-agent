"""A Channel's rows follow only what was said, in that order.

For any texts: the same writes leave the same rows, pages partition the history
without gaps or repeats, and a late read acknowledgement moves no cursor back.
"""

from __future__ import annotations

from helpers.context_store import CONTEXT
from helpers.conversation_rows import CONVERSATION, CONVERSATION_ROWS, PERSON, post
from helpers.held_contexts import HeldContext
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.communication.channel_reads import channel_messages, read_through
from perdura.kernel.communication.channel_rows import advance_read_cursor
from perdura.kernel.communication.message_rows import write_post
from perdura.kernel.communication.models import MessageContentKind, TextMessageContent
from perdura.kernel.communication.read_cursor_commands import AdvanceChannelReadCursor
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.rows import MESSAGE, READ_CURSOR
from perdura.primitive.identities import MessageId, OccurredAt


def _conversation(texts: list[str]) -> HeldContext:
    held = HeldContext(
        ContextRecord(
            context_id=CONTEXT,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="",
        )
    )
    held.write(lambda tx: tx.put(*CONVERSATION_ROWS))
    for index, text in enumerate(texts):
        data = post(
            f"message-{index}",
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
        )
        held.write(lambda tx, data=data: write_post(tx, data))
    return held


def _acknowledge(held: HeldContext, through: str, fact: str) -> None:
    held.write(
        lambda tx: advance_read_cursor(
            tx,
            AdvanceChannelReadCursor(
                channel_id=CONVERSATION,
                reader_endpoint_id=PERSON,
                through_message_id=MessageId(through),
                message_id=MessageId(fact),
                occurred_at=OccurredAt(9.0),
            ),
        )
    )


@given(st.lists(st.text(min_size=1), max_size=20))
def test_the_same_posts_leave_the_same_rows(texts: list[str]) -> None:
    left, right = _conversation(texts), _conversation(texts)

    said = left.ask(lambda rows: rows.all(MESSAGE))
    assert said == right.ask(lambda rows: rows.all(MESSAGE))
    assert [message.content.text for message in said] == texts


@given(st.lists(st.text(min_size=1), max_size=20), st.integers(1, 7))
def test_message_id_pagination_partitions_history_without_gaps_or_duplicates(
    texts: list[str], page_size: int
) -> None:
    held = _conversation(texts)

    received: list[MessageId] = []
    cursor: MessageId | None = None
    while True:
        page = held.ask(
            lambda rows, cursor=cursor: channel_messages(
                rows, CONVERSATION, limit=page_size, cursor=cursor
            )
        )
        received.extend(message.message_id for message in page.messages)
        if not page.has_more:
            break
        assert page.next_cursor is not None
        cursor = page.next_cursor

    assert received == [
        MessageId(f"message-{index}") for index in reversed(range(len(texts)))
    ]


@given(st.lists(st.text(min_size=1), min_size=2, max_size=20))
def test_a_stale_read_acknowledgement_keeps_the_latest_cursor(
    texts: list[str],
) -> None:
    held = _conversation(texts)
    latest = f"message-{len(texts) - 1}"

    _acknowledge(held, latest, "read-latest")
    reached = held.ask(
        lambda rows: read_through(rows, CONVERSATION, frozenset({PERSON}))
    )
    _acknowledge(held, "message-0", "read-stale")

    cursor = held.ask(
        lambda rows: rows.get(READ_CURSOR, str(CONVERSATION), str(PERSON))
    )
    assert cursor is not None
    assert cursor.through_message_id == latest
    assert cursor.through_index == reached
