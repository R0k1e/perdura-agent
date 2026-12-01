"""One volatile handshake between ingress publication and canonical acceptance."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import anyio


class IngressAcceptance[T]:
    def __init__(self) -> None:
        self._pending: dict[int, anyio.Event] = {}

    async def submit(self, event: T, enqueue: Callable[[T], Awaitable[None]]) -> None:
        identity = id(event)
        if identity in self._pending:
            raise ValueError("Ingress event already awaits acceptance")
        accepted = anyio.Event()
        self._pending[identity] = accepted
        try:
            await enqueue(event)
            await accepted.wait()
        finally:
            del self._pending[identity]

    async def acknowledge(self, event: T) -> None:
        accepted = self._pending.get(id(event))
        if accepted is None:
            raise ValueError("Ingress acknowledgement names no pending event")
        accepted.set()
