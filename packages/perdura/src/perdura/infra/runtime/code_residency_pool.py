"""The Host-wide limits on resident CodeRun processes.

Each Context with CodeRuns keeps one resident Python process. A process that
works has one of a fixed number of places, given in the order they are asked
for. It has none while all its code waits for what others commit, and is not
asked to close then, because its values are in use. One whose Context came to
rest has none either, and the resting processes together have a limit on memory
instead: beyond it the one idle longest is asked to close. A process between two
CodeRuns of one turn keeps its place, and is asked to close only when another
Context waits for one. A Context that is running code is never asked.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import anyio
from perdura.primitive.identities import ContextId


@dataclass(frozen=True)
class _Idle:
    # What a process at rest holds; None for one whose Context is still at work.
    resting_bytes: int | None
    reclaim: anyio.Event = field(default_factory=anyio.Event)


class CodeResidencyPool:
    """Admit resident CodeRun processes; reclaim the idle ones in LRU order."""

    def __init__(self, places: int, resting_bytes: int) -> None:
        self._places = anyio.CapacityLimiter(places)
        self._resting_bytes = resting_bytes
        self._processes: set[ContextId] = set()
        self._idle: OrderedDict[ContextId, _Idle] = OrderedDict()
        self._waiting = 0

    @asynccontextmanager
    async def hold(self, owner: ContextId) -> AsyncIterator[None]:
        """Admit `owner`'s resident process, for as long as it lives."""

        await self.run(owner)
        self._processes.add(owner)
        try:
            yield
        finally:
            self._processes.remove(owner)
            self.busy(owner)
            self.leave(owner)

    async def run(self, owner: ContextId) -> None:
        """Wait until `owner`'s process has a place to run code in."""

        self.busy(owner)
        self._waiting += 1
        try:
            while not self._has_place(owner):
                self._reclaim()
                await self._places.acquire_on_behalf_of(owner)
        finally:
            self._waiting -= 1

    def holds(self, owner: ContextId) -> bool:
        """Whether `owner` has a resident process now, idle or not."""

        return owner in self._processes

    def idle(self, owner: ContextId, resting_bytes: int | None) -> anyio.Event:
        """Mark `owner`'s process idle; the event is set when it should close.

        With the memory it holds it rests and gives its place back; without, its
        Context is still at work.
        """

        self.busy(owner)
        idle = self._idle[owner] = _Idle(resting_bytes)
        if resting_bytes is not None:
            self.leave(owner)
        self._reclaim()
        return idle.reclaim

    def busy(self, owner: ContextId) -> None:
        """`owner`'s process is not to be reclaimed: it is needed, or is gone."""

        self._idle.pop(owner, None)

    def leave(self, owner: ContextId) -> None:
        """Give `owner`'s place back, if it has one: nothing works in its process."""

        if self._has_place(owner):
            self._places.release_on_behalf_of(owner)

    def _has_place(self, owner: ContextId) -> bool:
        return owner in self._places.statistics().borrowers

    def _reclaim(self) -> None:
        resting = {
            owner: idle.resting_bytes
            for owner, idle in self._idle.items()
            if idle.resting_bytes is not None
        }
        held = sum(resting.values())
        for owner, size in resting.items():
            if held <= self._resting_bytes:
                break
            held -= size
            self._idle.pop(owner).reclaim.set()
        if self._waiting and self._places.available_tokens < 1:
            placed = (owner for owner in self._idle if self._has_place(owner))
            if (oldest := next(placed, None)) is not None:
                self._idle.pop(oldest).reclaim.set()


__all__ = ["CodeResidencyPool"]
