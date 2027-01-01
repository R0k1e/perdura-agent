"""Attaching an IM session leads its messages to one Channel, however often."""

from pathlib import Path

from helpers.context_store import CONTEXT, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION_ROWS,
    channel_rows,
    im_endpoint,
)
from helpers.stored_context import StoredContext
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.app.im_session_attachment import attach_im_session, im_session_channel_id
from perdura.kernel.communication.channel_rows import CHANNEL_COMMANDS, operator_channel
from perdura.kernel.communication.models import ImEndpointDescriptor
from perdura.kernel.context.rows import MEMBERSHIP
from perdura.primitive.identities import ChannelId, CommandId, OccurredAt

_CHAT = im_session_endpoint_id("slack", "team", "new-room")


class _Target(StoredContext):
    context_id = CONTEXT

    def command_id(self, operation: str) -> CommandId:
        return CommandId(operation)

    def clock(self) -> OccurredAt:
        return self.command_time()


async def test_a_session_moves_to_its_own_channel_and_stays_there(
    tmp_path: Path,
) -> None:
    old = ChannelId("old")
    store = await open_context_store(
        tmp_path / "domain.db", *CONVERSATION_ROWS, *channel_rows(old, _CHAT)
    )
    descriptor = im_endpoint(_CHAT, "slack", "team", "new-room").descriptor
    assert isinstance(descriptor, ImEndpointDescriptor)
    target = _Target(store, commands=CHANNEL_COMMANDS, time=5.0)

    channel_id = await attach_im_session(
        target, descriptor=descriptor, member_endpoint_id=AGENT
    )
    assert channel_id == im_session_channel_id(CONTEXT, _CHAT)
    members = await store.read(
        lambda rows: rows.where(MEMBERSHIP, "endpoint", str(_CHAT))
    )
    assert [member.channel_id for member in members] == [channel_id]

    target.submitted.clear()
    await attach_im_session(target, descriptor=descriptor, member_endpoint_id=AGENT)
    assert target.submitted == []
    channel = await store.read(lambda rows: operator_channel(rows, CONTEXT))
    assert channel is not None
    await store.log.close()
