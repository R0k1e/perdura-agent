"""A receipt asks whether a person wrote to the Agent."""

from pathlib import Path

from helpers.context_store import open_context_store
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.app.context_receipt_projection import anyone_wrote
from perdura.kernel.communication.models import (
    MessageAddressing,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
)

ADA, BEN, EVE = (context_endpoint_id(ContextId(name)) for name in ("ada", "ben", "eve"))


def _text(writer: EndpointId, addressing: MessageAddressing):
    return PostedCommunicationMessage(
        message_id=MessageId(f"{addressing}-text"),
        channel_id=ChannelId("team"),
        sender_endpoint_id=writer,
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
        attachments=(),
        reply_to=None,
        occurred_at=OccurredAt(1),
        origin=None,
        addressing=addressing,
    )


async def test_only_a_text_to_the_agent_counts(tmp_path: Path) -> None:
    beside = next(
        kind for kind in MessageAddressing if kind is not MessageAddressing.DIRECTED
    )
    store = await open_context_store(
        tmp_path / "context.db",
        _text(ADA, MessageAddressing.DIRECTED),
        _text(BEN, beside),
    )
    try:
        assert await store.read(lambda rows: anyone_wrote(rows, (EVE, ADA)))
        assert not await store.read(lambda rows: anyone_wrote(rows, (EVE, BEN)))
    finally:
        await store.log.close()
