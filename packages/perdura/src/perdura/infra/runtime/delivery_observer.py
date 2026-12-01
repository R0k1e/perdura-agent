"""Body-free Context log notifications driving durable delivery catch-up."""

from __future__ import annotations

from typing import Protocol

import anyio
from anyio import ClosedResourceError, WouldBlock
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from perdura.kernel.actor.domain_command import ObserverPublishFailure
from perdura.primitive.identities import ContextId, LogPosition
from returns.result import Failure, Result, Success


class DeliveryCatchUp(Protocol):
    async def catch_up(self, context_id: ContextId) -> None: ...


class DeliveryAdvanceSignal:
    """Coalescing LogAdvanceObserver; notification bodies never carry state."""

    def __init__(self) -> None:
        sender, receiver = anyio.create_memory_object_stream[LogPosition](1)
        self._sender: MemoryObjectSendStream[LogPosition] = sender
        self._receiver: MemoryObjectReceiveStream[LogPosition] = receiver

    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        try:
            self._sender.send_nowait(through_position)
        except WouldBlock:
            return Success(None)
        except ClosedResourceError as error:
            return Failure(
                ObserverPublishFailure(
                    location="delivery_observer.DeliveryAdvanceSignal.publish",
                    reason=str(error) or type(error).__qualname__,
                    through_position=through_position,
                )
            )
        return Success(None)

    async def receive(self) -> LogPosition:
        return await self._receiver.receive()

    async def aclose(self) -> None:
        await self._sender.aclose()
        await self._receiver.aclose()


class DeliveryObserverRuntime:
    """Structured observer loop; the composition root owns its task group."""

    def __init__(
        self,
        *,
        context_id: ContextId,
        signal: DeliveryAdvanceSignal,
        executor: DeliveryCatchUp,
    ) -> None:
        self._context_id = context_id
        self._signal = signal
        self._executor = executor

    async def startup(self) -> None:
        """Recover obligations even when every prior notification was lost."""

        await self._executor.catch_up(self._context_id)

    async def process_next(self) -> None:
        await self._signal.receive()
        await self._executor.catch_up(self._context_id)

    async def run(self) -> None:
        await self.startup()
        while True:
            await self.process_next()


__all__ = [
    "DeliveryAdvanceSignal",
    "DeliveryCatchUp",
    "DeliveryObserverRuntime",
]
