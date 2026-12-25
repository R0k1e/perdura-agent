"""The order in which one code's sends reach one Channel.

The Host carries out the calls of a code beside each other, so a later one may be
ready first. A send takes its place for its Channel when its call arrives and
is prepared only when no earlier place is still held. Another Channel, another
code and every other call have nothing to do with it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import anyio
from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.json import JsonValue
from perdura.abi.plugin.channel import ChannelOperation
from perdura.kernel.communication.context_opening import (
    operator_channel_id,
    parent_context_channel_id,
)
from perdura.primitive.identities import ChannelId, ContextId

_POSTS_IN_ITS_CHANNEL = frozenset(
    {
        ChannelOperation.SEND.value,
        InteractionOperation.REQUEST_APPROVAL.value,
        InteractionOperation.REQUEST_CONFIRMATION.value,
        InteractionOperation.COLLECT_INPUT.value,
        InteractionOperation.COLLECT_SECRET.value,
        InteractionOperation.CHOOSE_ONE.value,
        InteractionOperation.CHOOSE_MANY.value,
    }
)
# An Email is posted in the Channel of the person before it leaves.
_EMAILS = frozenset({"email.send", "email.reply"})


def channel_of_send(
    name: str, arguments: JsonValue, sender: ContextId
) -> ChannelId | None:
    """The Channel this call posts a Message in, None for every other call."""

    if name in _EMAILS:
        return operator_channel_id(sender)
    if not isinstance(arguments, dict):
        return None
    if name == ContextHostOperation.SEND.value:
        receiver = arguments.get("context_id")
        return (
            parent_context_channel_id(ContextId(receiver), sender)
            if isinstance(receiver, str)
            else None
        )
    channel_id = arguments.get("channel_id")
    if name not in _POSTS_IN_ITS_CHANNEL or not isinstance(channel_id, str):
        return None
    return ChannelId(channel_id)


class SendPlace:
    """The place of one send behind the earlier ones of its code."""

    def __init__(self, before: SendPlace | None) -> None:
        self._before = before
        self._given_up = anyio.Event()

    async def reached(self) -> None:
        """Wait until every earlier send is posted, has failed or waits for a person."""

        while (before := self._before) is not None:
            await before._given_up.wait()
            # It may have given its place up while others were still before it.
            self._before = before._before

    def give_up(self) -> None:
        self._given_up.set()


class SendPlaces:
    """The last place taken for each Channel by one code."""

    def __init__(self) -> None:
        self._last: dict[ChannelId, SendPlace] = {}

    def take(self, channel_id: ChannelId) -> SendPlace:
        place = SendPlace(self._last.get(channel_id))
        self._last[channel_id] = place
        return place


_place: ContextVar[SendPlace | None] = ContextVar("perdura_send_place", default=None)


@contextmanager
def bind_send_place(place: SendPlace | None) -> Iterator[None]:
    """Let the call started in this scope find its place."""

    token = _place.set(place)
    try:
        yield
    finally:
        _place.reset(token)


def bound_send_place() -> SendPlace | None:
    return _place.get()


__all__ = [
    "SendPlace",
    "SendPlaces",
    "bind_send_place",
    "bound_send_place",
    "channel_of_send",
]
