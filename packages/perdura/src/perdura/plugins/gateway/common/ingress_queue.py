"""Bounded ingress enqueue execution shared by gateway adapters."""

from __future__ import annotations

import asyncio

from perdura.abi.plugin.gateway import QueueBackpressurePolicy


class IngressQueueFullError(RuntimeError):
    """The configured shed policy rejected one item from a full ingress queue."""

    def __init__(self, *, adapter: str, maxsize: int) -> None:
        self.adapter = adapter
        self.maxsize = maxsize
        super().__init__(
            f"[{adapter}] ingress queue full (maxsize={maxsize}); message "
            "rejected under SHED_WITH_ERROR policy, not silently dropped"
        )


async def enqueue_with_policy[T](
    queue: asyncio.Queue[T],
    item: T,
    *,
    policy: QueueBackpressurePolicy,
    adapter: str,
) -> None:
    """Enqueue one item under the configured gateway backpressure policy."""
    if policy is QueueBackpressurePolicy.BLOCK:
        await queue.put(item)
        return
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        raise IngressQueueFullError(adapter=adapter, maxsize=queue.maxsize) from None


__all__ = [
    "IngressQueueFullError",
    "enqueue_with_policy",
]
