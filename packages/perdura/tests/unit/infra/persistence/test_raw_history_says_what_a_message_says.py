"""Raw history names a Message as stored, and says beside it what it holds."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, SOURCE, ContextStore, open_context_store
from helpers.conversation_rows import AGENT, CONVERSATION_ROWS, agent_endpoint, post
from helpers.row_commands import commit
from helpers.rows_read import record_rows_read
from perdura.abi.notice.message_history import MessageHistoryRecord
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.infra.diagnostics.message_log_access import (
    SqliteDiagnosticsMessageLogReader,
    code_run_ids,
)
from perdura.kernel.communication.message_commands import POST_MESSAGE, new_post
from perdura.kernel.communication.message_rows import MESSAGE_COMMANDS
from perdura.kernel.communication.models import ChannelDefinition, ChannelName
from perdura.kernel.context.received_message import (
    CONTEXT_MESSAGE_RECEIVED,
    RECEIVE_CONTEXT_MESSAGE,
    ReceiveContextMessage,
)
from perdura.kernel.context.received_rows import RECEIVED_COMMANDS
from perdura.kernel.context.rows import MESSAGE
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.storage")]

_CHILD = ContextId("context-2")
_SHARED = ChannelId("shared")


async def _post(store: ContextStore, name: str, **fields: object) -> None:
    await commit(
        store,
        MESSAGE_COMMANDS,
        POST_MESSAGE,
        post(name, sender=AGENT, **fields),
        command_id=name,
    )


async def _receive(store: ContextStore, name: str, text: str) -> None:
    data = ReceiveContextMessage(
        context_id=CONTEXT,
        source_context_id=_CHILD,
        message=new_post(
            MessageId(name),
            channel_id=_SHARED,
            sender=context_endpoint_id(_CHILD),
            says=text,
            at=OccurredAt(2.0),
        ).message,
        channel=ChannelDefinition(channel_id=_SHARED, name=ChannelName("Shared")),
        endpoints=(agent_endpoint(CONTEXT), agent_endpoint(_CHILD)),
        members=(AGENT, context_endpoint_id(_CHILD)),
        message_id=MessageId(f"{name}-received"),
        occurred_at=OccurredAt(3.0),
        source=SOURCE,
    )
    await commit(
        store, RECEIVED_COMMANDS, RECEIVE_CONTEXT_MESSAGE, data, command_id=name
    )


async def _shown(store: ContextStore, database: Path) -> list[MessageHistoryRecord]:
    """The records of the Messages; a page and a diagnostics export agree."""

    page = await store.log.read_history(after=LogPosition(0), limit=100)
    assert page.next_after_position is None
    assert (
        tuple(SqliteDiagnosticsMessageLogReader(database).iter_records())
        == page.records
    )
    return [record for record in page.records if record.posted is not None]


def _text(record: MessageHistoryRecord) -> object:
    assert record.posted is not None
    assert record.posted.unreadable is None
    message = record.posted.message
    assert isinstance(message, dict)
    content = message["content"]
    assert isinstance(content, dict)
    return content["text"]


async def test_a_record_says_the_text_of_the_message_it_names(tmp_path: Path) -> None:
    database = tmp_path / "domain.db"
    store = await open_context_store(database, *CONVERSATION_ROWS)
    await _post(store, "said here", code_run_id="run-1")
    await _receive(store, "said there", "From the child.")

    here, there = await _shown(store, database)
    await store.log.close()

    assert _text(here) == "said here"
    assert _text(there) == "From the child."
    # What is stored stays as it is, and the record still belongs to its CodeRun.
    assert here.data == {"channel_id": post("any").message.channel_id}
    assert there.message_name == CONTEXT_MESSAGE_RECEIVED
    assert code_run_ids(here) == {"run-1"}


async def test_a_record_stays_when_its_message_cannot_be_read(tmp_path: Path) -> None:
    database = tmp_path / "domain.db"
    store = await open_context_store(database, *CONVERSATION_ROWS)
    for name in ("damaged", "missing", "whole"):
        await _post(store, name)
    with closing(sqlite3.connect(database)) as connection, connection:
        for change in (
            "UPDATE object SET body = X'7b7d' WHERE kind = ? AND key LIKE ?",
            "DELETE FROM object WHERE kind = ? AND key LIKE ?",
        ):
            named = "%damaged%" if change.startswith("UPDATE") else "%missing%"
            assert connection.execute(change, (MESSAGE.name, named)).rowcount == 1

    damaged, missing, whole = await _shown(store, database)
    await store.log.close()

    for record, name, reason in (
        (damaged, "damaged", "differs from its checksum"),
        (missing, "missing", "holds no Message row"),
    ):
        assert record.message_id == name
        assert record.posted is not None
        assert record.posted.message is None
        assert reason in str(record.posted.unreadable)
    assert _text(whole) == "whole"


async def test_a_page_reads_no_more_messages_than_it_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "domain.db"
    store = await open_context_store(database, *CONVERSATION_ROWS)
    for index in range(60):
        await _post(store, f"message-{index}")
    seen = record_rows_read(monkeypatch)

    page = await store.log.read_history(after=LogPosition(10), limit=20)
    await store.log.close()

    assert len(page.records) == 20
    assert page.next_after_position == page.records[-1].position
    assert 0 < seen.of(database, MESSAGE) <= 20
