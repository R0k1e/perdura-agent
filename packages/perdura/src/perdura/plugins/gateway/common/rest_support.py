from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from perdura.abi.plugin.gateway import IMEvent, IngressQueueConfigPort
from perdura.plugins.gateway.common.ingress_queue import enqueue_with_policy


class IdleAdapterMixin:
    """Helper for adapters that currently have no inbound transport loop."""

    _stop_event: asyncio.Event

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.disconnect()

    async def connect(self) -> None:
        raise NotImplementedError

    async def disconnect(self) -> None:
        raise NotImplementedError

    def _reset_stop_event(self) -> None:
        self._stop_event = asyncio.Event()


class EventQueueAdapterMixin(IdleAdapterMixin):
    _queue: asyncio.Queue[IMEvent | None]
    _queue_config: IngressQueueConfigPort

    def init_event_queue(self, *, queue_config: IngressQueueConfigPort) -> None:
        """Initialize the bounded inbound stream owned by an adapter."""
        self._queue_config = queue_config
        self._queue = asyncio.Queue(maxsize=queue_config.maxsize)
        self._reset_stop_event()

    async def close_event_queue(self) -> None:
        """Signal closure without blocking on an already-full bounded queue.

        The stop sentinel wakes a consumer parked on an empty queue; on a full
        queue there is no room for it, but `iter_queued_events` drains every
        queued event and then observes `_stop_event` directly, so
        closing a saturated connection still finishes.
        """
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except asyncio.QueueFull:
            pass

    async def iter_queued_events(self) -> AsyncIterator[IMEvent]:
        """Yield admitted events in order until this adapter closes its stream."""
        while True:
            if self._queue.empty() and self._stop_event.is_set():
                return
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def queue_event(self, event: IMEvent) -> None:
        """Enqueue one inbound event under `self._queue_config`'s policy.

        SHED_WITH_ERROR raises `IngressQueueFullError`; the caller — a
        webhook/REST ingestion method — must let that propagate to its own
        caller (the HTTP handler), which turns it into an explicit error
        response instead of silently discarding a command-bearing message.
        """
        await enqueue_with_policy(
            self._queue,
            event,
            policy=self._queue_config.backpressure_policy,
            adapter=type(self).__name__,
        )
