"""What a Message says is in its row, and everything else names the Message."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

from helpers.context_store import CONTEXT, SOURCE, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION_ROWS,
    agent_endpoint,
    post,
)
from helpers.row_commands import commit
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.infra.persistence.message_log.codec import decode_payload_bytes
from perdura.infra.persistence.message_log.object_rows import SQLiteRows
from perdura.kernel.communication.message_commands import POST_MESSAGE, new_post
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.models import ChannelDefinition, ChannelName
from perdura.kernel.context.received_message import (
    RECEIVE_CONTEXT_MESSAGE,
    ReceiveContextMessage,
)
from perdura.kernel.context.received_rows import RECEIVED_COMMANDS
from perdura.kernel.context.section_rows import read_sections, write_sections
from perdura.kernel.inbox.claims import find_input
from perdura.kernel.inbox.said_rows import what_input_says
from perdura.kernel.messaging.rows import RowPage
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
)

_CHILD = ContextId("context-2")
_SHARED = ChannelId("shared")
_TEXT = "The ledger adds up to 4,217 coins."


def _holding(database: Path, text: str) -> list[str]:
    """Where a store holds this text: the kind of a row, or the name of a fact."""

    with closing(sqlite3.connect(database)) as connection:
        facts = [
            (str(name), decode_payload_bytes(body))
            for name, body in connection.execute(
                "SELECT name, data_json FROM message_log"
            )
        ]
        rows = SQLiteRows(connection, LogPosition(0))
        held = [
            (kind, row.body)
            for kind in rows.kinds()
            for row in rows.select(kind, RowPage())
        ]
    return [name for name, body in (*facts, *held) if text in body]


def _received() -> ReceiveContextMessage:
    return ReceiveContextMessage(
        context_id=CONTEXT,
        source_context_id=_CHILD,
        message=new_post(
            MessageId("said"),
            channel_id=_SHARED,
            sender=context_endpoint_id(_CHILD),
            says=_TEXT,
            at=OccurredAt(2.0),
        ).message,
        channel=ChannelDefinition(channel_id=_SHARED, name=ChannelName("Shared")),
        endpoints=(agent_endpoint(CONTEXT), agent_endpoint(_CHILD)),
        members=(AGENT, context_endpoint_id(_CHILD)),
        message_id=MessageId("received"),
        occurred_at=OccurredAt(3.0),
        source=SOURCE,
    )


async def test_a_post_and_a_received_copy_keep_their_text_in_one_row(
    tmp_path: Path,
) -> None:
    content = {"kind": "text", "text": _TEXT}
    for name, commands, command, data, sender in (
        (
            "posted",
            MESSAGE_COMMANDS,
            POST_MESSAGE,
            post("said", content=content),
            "the person",
        ),
        (
            "received",
            RECEIVED_COMMANDS,
            RECEIVE_CONTEXT_MESSAGE,
            _received(),
            f"{_CHILD} in {_SHARED}",
        ),
    ):
        database = tmp_path / f"{name}.db"
        store = await open_context_store(database, *CONVERSATION_ROWS)
        await commit(store, commands, command, data, command_id=name)

        # The input and the prompt still say it, from the one row.
        entry = await store.read(lambda rows: find_input(rows, MessageId("said")))
        assert entry is not None
        said = await store.read(lambda rows, held=entry: what_input_says(rows, held))
        assert said.name == "communication.message_posted"
        assert isinstance(said.body, dict)
        assert said.body["content"] == content
        shown = await store.read(read_sections)
        assert [item.text for item in shown.tail] == [f"said from {sender}:\n{_TEXT}"]
        await store.log.close()

        assert _holding(database, _TEXT) == ["message"]


async def test_an_entry_the_agent_rewrote_keeps_its_own_text(tmp_path: Path) -> None:
    database = tmp_path / "domain.db"
    store = await open_context_store(database, *CONVERSATION_ROWS)
    for name in ("first", "second"):
        await commit(
            store,
            MESSAGE_COMMANDS,
            POST_MESSAGE,
            post(name, content={"kind": "text", "text": f"{name}: {_TEXT}"}),
            command_id=name,
        )
    before = await store.read(read_sections)
    rewritten = before.tail[0].model_copy(update={"text": "The first was read."})
    after = before.model_copy(update={"tail": (rewritten, before.tail[1])})

    await store.step(lambda tx: write_sections(tx, before, after))

    assert await store.read(read_sections) == after
    await store.log.close()
    assert _holding(database, "The first was read.") == ["section_entry"]
    assert _holding(database, f"second: {_TEXT}") == ["message"]
