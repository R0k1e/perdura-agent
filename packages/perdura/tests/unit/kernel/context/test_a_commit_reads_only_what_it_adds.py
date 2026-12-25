"""A posted Message costs its commit the same however long the conversation is.

The post is one Command on the Context's store. Every lookup it makes --
duplicate identity, the reply parent, the section tail -- asks for the rows it
needs, so it reads as many rows of a long history as of a short one.
"""

from pathlib import Path

import pytest
from helpers.conversation_rows import post
from helpers.lived_context import LivedContext, open_lived_context
from helpers.rows_read import record_rows_read
from perdura.abi.plugin.endpoint import context_endpoint_id, dashboard_endpoint_id
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import POST_MESSAGE
from perdura.kernel.context.rows import CONTEXT_KINDS, MESSAGE
from perdura.primitive.identities import EndpointId, MessageId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.context")]


async def _post(context: LivedContext, index: int, sender: EndpointId) -> None:
    await context.happens(
        POST_MESSAGE,
        post(
            f"entry-{index}",
            sender=sender,
            at=context.time,
            channel_id=operator_channel_id(context.store.context_id),
            reply_to=MessageId(f"entry-{index - 1}") if index % 3 == 2 else None,
        ),
    )


async def _reads_of_one_post(
    database: Path, monkeypatch: pytest.MonkeyPatch, history: int, own: bool
) -> dict[str, int]:
    context = await open_lived_context(database)
    try:
        context_id = context.store.context_id
        sender = (
            context_endpoint_id(context_id)
            if own
            else dashboard_endpoint_id(context_id)
        )
        for index in range(history):
            await _post(context, index, sender)
        with monkeypatch.context() as watched:
            seen = record_rows_read(watched)
            await _post(context, history, sender)
        read = {kind.name: seen.of(database, kind) for kind in CONTEXT_KINDS}
        held = await context.store.read(lambda rows: rows.all(MESSAGE))
        assert len(held) == history + 1
    finally:
        await context.close()
    return read


@pytest.mark.parametrize("own", [True, False], ids=["own", "person"])
async def test_a_post_reads_the_same_rows_at_any_history_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: bool
) -> None:
    short = await _reads_of_one_post(tmp_path / "short.db", monkeypatch, 60, own)
    long = await _reads_of_one_post(tmp_path / "long.db", monkeypatch, 198, own)
    # Both lengths are multiples of three, so each last post is plain.
    assert long == short
    # Fewer rows than the shorter history holds: none is read per Message.
    assert 0 < sum(long.values()) < 60
