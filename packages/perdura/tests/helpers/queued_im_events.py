"""The inbound side of an IM adapter double: a test offers what the Host receives."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from perdura.abi.plugin.gateway import IMEvent


class QueuedIMEvents:
    """Yield offered events in order until the double is disconnected."""

    def __init__(self) -> None:
        self._offered: asyncio.Queue[IMEvent | None] = asyncio.Queue()
        self.disconnect_count = 0

    async def offer(self, event: IMEvent) -> None:
        await self._offered.put(event)

    async def disconnect(self) -> None:
        self.disconnect_count += 1
        await self._offered.put(None)

    async def events(self) -> AsyncIterator[IMEvent]:
        while (event := await self._offered.get()) is not None:
            yield event
