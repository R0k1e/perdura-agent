"""Start execution after its canonical source observers and release it first."""

from dataclasses import dataclass
from typing import Protocol

from anyio import CancelScope, fail_after
from perdura.infra.runtime.stop_budget import unwind_seconds
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.primitive.identities import ContextId


class ContextServices(Protocol):
    async def start(self, context_id: ContextId) -> None: ...
    async def stop(self, context_id: ContextId) -> None: ...


@dataclass(frozen=True)
class ContextExecutionObservers:
    observers: ContextServices
    execution: ContextServices
    cleanup_timeout_seconds: float
    stop_clock: SharedStopClock | None = None

    def __post_init__(self) -> None:
        if self.cleanup_timeout_seconds <= 0:
            raise ValueError("Context execution cleanup requires a positive timeout")

    async def start(self, context_id: ContextId) -> None:
        try:
            await self.observers.start(context_id)
            await self.execution.start(context_id)
        except BaseException:
            with (
                CancelScope(shield=True),
                fail_after(
                    unwind_seconds(self.stop_clock, self.cleanup_timeout_seconds)
                ),
            ):
                await self.stop(context_id)
            raise

    async def stop(self, context_id: ContextId) -> None:
        try:
            await self.execution.stop(context_id)
        finally:
            await self.observers.stop(context_id)
