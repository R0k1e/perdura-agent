"""The Host-wide limit on resident CodeRun processes, reclaimed least recently used.

Each Context with CodeRuns keeps one resident Python process. The pool admits
at most a fixed number at once. A Context whose process runs nothing marks it
idle; when another Context needs a place and none is free, the process idle
longest is asked to close. A Context that is running code is never asked.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
from perdura.primitive.identities import ContextId


class CodeResidencyPool:
    """Admit resident CodeRun processes; reclaim the idle ones in LRU order."""

    def __init__(self, limit: int) -> None:
        self._limiter = anyio.CapacityLimiter(limit)
        self._idle: OrderedDict[ContextId, anyio.Event] = OrderedDict()
        self._waiting = 0

    @asynccontextmanager
    async def hold(self, owner: ContextId) -> AsyncIterator[None]:
        """One place for `owner`'s resident process, for as long as it lives."""

        self._waiting += 1
        try:
            self._reclaim_oldest()
            await self._limiter.acquire_on_behalf_of(owner)
        finally:
            self._waiting -= 1
        try:
            yield
        finally:
            self.busy(owner)
            self._limiter.release_on_behalf_of(owner)

    def holds(self, owner: ContextId) -> bool:
        """Whether `owner` has a resident process now, idle or not."""

        return owner in self._limiter.statistics().borrowers

    def idle(self, owner: ContextId) -> anyio.Event:
        """Mark `owner`'s process idle; the event is set when it should close."""

        self._idle.pop(owner, None)
        reclaim = anyio.Event()
        self._idle[owner] = reclaim
        self._reclaim_oldest()
        return reclaim

    def busy(self, owner: ContextId) -> None:
        """`owner`'s process runs code again, or is gone."""

        self._idle.pop(owner, None)

    def _reclaim_oldest(self) -> None:
        if self._waiting and self._limiter.available_tokens < 1 and self._idle:
            _, reclaim = self._idle.popitem(last=False)
            reclaim.set()


__all__ = ["CodeResidencyPool"]
