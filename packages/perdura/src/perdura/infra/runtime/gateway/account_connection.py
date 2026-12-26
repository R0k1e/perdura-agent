"""Where the Host connects an account and receives from it, until its stop.

Both end once the stop of the Host has begun. An adapter does not know of the
stop: it is cancelled, as it is when its account is disconnected.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Protocol

import anyio
from loguru import logger
from perdura.abi.plugin.provider_stream_liveness import (
    HostIsStopping,
    ends_with_provider_stop,
)


class AccountTransport(Protocol):
    async def connect(self) -> None: ...

    async def disconnect(self) -> None: ...


async def open_account[TransportT: AccountTransport](
    transport: TransportT,
) -> TransportT:
    """Connect `transport`, or close all it opened and raise."""

    try:
        with ends_with_provider_stop() as stop:
            if not stop.cancel_called:
                await transport.connect()
        if stop.cancel_called:
            raise HostIsStopping
    except BaseException:
        with anyio.CancelScope(shield=True):
            try:
                await transport.disconnect()
            except Exception as error:
                # The text of a provider error can carry a credential.
                logger.critical(
                    "[account-connection] a connection that was given up did not "
                    "close; transport={} exception_type={!r}",
                    type(transport).__qualname__,
                    type(error).__qualname__,
                )
        raise
    return transport


async def received_until_stop[EventT](
    events: AsyncIterator[EventT],
) -> AsyncIterator[EventT]:
    """The events of one account until the stream or the Host ends.

    An adapter reconnects inside its stream, so it does not after this. An
    event that is being handled is not cut off.
    """

    while True:
        with ends_with_provider_stop() as stop:
            try:
                event = await anext(events)
            except StopAsyncIteration:
                return
        if stop.cancel_called:
            return
        yield event


__all__ = [
    "AccountTransport",
    "open_account",
    "received_until_stop",
]
