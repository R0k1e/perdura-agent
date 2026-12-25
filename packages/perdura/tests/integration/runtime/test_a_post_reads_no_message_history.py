"""A post into a long history is committed without reading the history."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers.context_store import open_context_store
from helpers.conversation_rows import AGENT, CONVERSATION, CONVERSATION_ROWS, post
from helpers.rows_read import record_rows_read
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.models import (
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.rows import MESSAGE
from perdura.kernel.messaging.command_refusal import CommandRefusal
from perdura.primitive.identities import MessageId, OccurredAt

pytestmark = pytest.mark.contract_family("runtime.storage")

HISTORY = 10_000


def _earlier(index: int) -> PostedCommunicationMessage:
    return PostedCommunicationMessage(
        message_id=MessageId(f"earlier-{index}"),
        channel_id=CONVERSATION,
        sender_endpoint_id=AGENT,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text=f"{index}"),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(10 + index),
        origin=None,
    )


@pytest.mark.anyio
async def test_posts_into_a_long_history_read_only_their_own_identities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "context.db"
    history = tuple(_earlier(index) for index in range(HISTORY))
    store = await open_context_store(database, *CONVERSATION_ROWS, *history)
    posted = tuple(MessageId(f"posted-{index}") for index in range(40))
    seen = record_rows_read(monkeypatch)

    async def commit(command_id: str, message_id: str, at: int) -> None:
        await store.run(
            MESSAGE_COMMANDS,
            POST_MESSAGE,
            post(message_id, sender=AGENT, at=1_000_000 + at),
            command_id=command_id,
        )

    try:
        for index, message_id in enumerate(posted):
            await commit(f"post-{index}", message_id, index)
        # No commit read a Message that was there before it.
        assert seen.of(database, MESSAGE) <= len(posted)
        # An identity the history already has is refused, and the store goes on.
        with pytest.raises(CommandRefusal):
            await commit("post-again", "earlier-3", len(posted))
        await commit("post-last", "last", len(posted) + 1)
        messages = await store.read(lambda rows: rows.all(MESSAGE))
    finally:
        await store.log.close()

    assert messages[:HISTORY] == history
    assert tuple(message.message_id for message in messages[HISTORY:]) == (
        *posted,
        MessageId("last"),
    )
