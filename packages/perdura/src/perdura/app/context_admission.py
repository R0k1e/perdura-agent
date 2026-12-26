"""The shared serialization boundary for lineage policy changes and admission."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anyio
from perdura.abi.execution.syscall_budget import outside_the_syscall_ceiling


class ContextAdmissionCoordinator:
    def __init__(self) -> None:
        self._lock = anyio.Lock()

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        # Admission queues runtime Commands, before provider work can begin.
        with outside_the_syscall_ceiling():
            await self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()

    @asynccontextmanager
    async def held(self) -> AsyncIterator[None]:
        """The hold this task already has, else a new one.

        For what reads or commits under the hold and never waits for others.
        What waits uses ``hold``, which refuses a task that already has it.
        """

        if self.held_by_current_task():
            yield
            return
        async with self.hold():
            yield

    async def settled(self) -> None:
        """Wait until the admission in progress has finished; nothing new starts on it."""
        if self._lock.statistics().owner == anyio.get_current_task():
            return
        async with self.hold():
            pass

    def held_by_current_task(self) -> bool:
        owner = self._lock.statistics().owner
        return owner is not None and owner.id == anyio.get_current_task().id

    def require_held(self) -> None:
        owner = self._lock.statistics().owner
        if owner is None or owner.id != anyio.get_current_task().id:
            raise RuntimeError(
                "This command requires the owning admission coordinator hold"
            )
