"""Attaching an IM session leads its messages to one Channel, however often."""

from collections.abc import Callable
from pathlib import Path

from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.conversation_rows import (
    AGENT,
    CONVERSATION_ROWS,
    channel_rows,
    im_endpoint,
)
from perdura.abi.plugin.endpoint import im_session_endpoint_id
from perdura.app.im_session_attachment import attach_im_session, im_session_channel_id
from perdura.kernel.communication.channel_rows import CHANNEL_COMMANDS, operator_channel
from perdura.kernel.communication.models import ImEndpointDescriptor
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import MEMBERSHIP
from perdura.kernel.messaging.command import Command
from perdura.primitive.identities import ChannelId, CommandId, ContextId, OccurredAt

_CHAT = im_session_endpoint_id("slack", "team", "new-room")


class _Target:
    def __init__(self, store: ContextStore) -> None:
        self._store = store
        self.submitted: list[str] = []

    @property
    def context_id(self) -> ContextId:
        return CONTEXT

    async def read[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self._store.read(question)

    def command_id(self, operation: str) -> CommandId:
        return CommandId(operation)

    def clock(self) -> OccurredAt:
        return OccurredAt(5.0)

    async def submit(self, command: Command) -> None:
        self.submitted.append(str(command.name))
        await self._store.run(
            CHANNEL_COMMANDS,
            command.name,
            command.data,
            command_id=str(command.command_id),
        )


async def test_a_session_moves_to_its_own_channel_and_stays_there(
    tmp_path: Path,
) -> None:
    old = ChannelId("old")
    store = await open_context_store(
        tmp_path / "domain.db", *CONVERSATION_ROWS, *channel_rows(old, _CHAT)
    )
    descriptor = im_endpoint(_CHAT, "slack", "team", "new-room").descriptor
    assert isinstance(descriptor, ImEndpointDescriptor)
    target = _Target(store)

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
