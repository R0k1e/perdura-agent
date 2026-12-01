"""Rate-limit models and runtime for VFS syscall dispatch."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass


@dataclass(frozen=True)
class OpRateLimit:
    """Rate-limit spec for a single syscall resource type."""

    max_concurrent: int = 0
    rate: int = 0
    window_secs: float = 60.0


class OpLimiter:
    """Enforces concurrency and sliding-window rate limits for one resource type."""

    def __init__(self, spec: OpRateLimit) -> None:
        self._sem: asyncio.Semaphore | None = (
            asyncio.Semaphore(spec.max_concurrent) if spec.max_concurrent > 0 else None
        )
        self._rate_sem: asyncio.Semaphore | None = (
            asyncio.Semaphore(spec.rate) if spec.rate > 0 else None
        )
        self._window = spec.window_secs

    async def acquire(self) -> None:
        if self._rate_sem is not None:
            await self._acquire_rate_slot()
        if self._sem is not None:
            await self._sem.acquire()

    def release(self) -> None:
        if self._sem is not None:
            self._sem.release()

    async def _acquire_rate_slot(self) -> None:
        rate_sem = self._rate_sem
        if rate_sem is None:
            return
        await rate_sem.acquire()
        # Expiry performs one synchronous semaphore release. The event loop owns
        # its timer; no coroutine or task survives a dispatch or loop shutdown.
        asyncio.get_running_loop().call_later(self._window, rate_sem.release)
