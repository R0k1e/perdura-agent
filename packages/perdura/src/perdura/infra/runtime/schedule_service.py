"""RAII nearest-deadline service for durable Context schedules."""

from __future__ import annotations

import time
from enum import StrEnum
from typing import Final, Protocol

import anyio
from anyio import ClosedResourceError, EndOfStream, WouldBlock
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from perdura.kernel.actor.log_advance_observer import ObserverPublishFailure
from perdura.primitive.identities import ContextId, LogPosition, OccurredAt
from pydantic import BaseModel, ConfigDict
from returns.result import Failure, Result, Success


class ScheduleReconciler(Protocol):
    async def reconcile(self, context_id: ContextId) -> OccurredAt | None: ...


class ScheduleClock(Protocol):
    async def wait_until(self, due_at: OccurredAt) -> None: ...


# How long one sleep of a wait runs before the wall clock is read again. The
# clock under `anyio.sleep` does not count time the machine spends asleep, so
# this also bounds how late a due time passed during such a sleep is noticed.
_WALL_CLOCK_RECHECK_SECONDS: Final = 60.0


class SystemScheduleClock:
    def now(self) -> float:
        return time.time()

    async def wait_until(self, due_at: OccurredAt) -> None:
        while (remaining := float(due_at) - self.now()) > 0:
            await anyio.sleep(min(remaining, _WALL_CLOCK_RECHECK_SECONDS))


class _WakeKind(StrEnum):
    LOG_ADVANCED = "log_advanced"
    DEADLINE_ELAPSED = "deadline_elapsed"


class _Wake(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: _WakeKind
    generation: int


class ScheduleAdvanceSignal:
    """Coalesce body-free log hints with the active deadline wake-up."""

    def __init__(self) -> None:
        sender, receiver = anyio.create_memory_object_stream[_Wake](1)
        self._sender: MemoryObjectSendStream[_Wake] = sender
        self._receiver: MemoryObjectReceiveStream[_Wake] = receiver

    def publish(
        self,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        return self._send(
            _Wake(kind=_WakeKind.LOG_ADVANCED, generation=0),
            through_position=through_position,
        )

    def deadline_elapsed(self, generation: int) -> None:
        self._send(
            _Wake(kind=_WakeKind.DEADLINE_ELAPSED, generation=generation),
            through_position=LogPosition(0),
        )

    async def receive(self) -> _Wake:
        return await self._receiver.receive()

    async def aclose(self) -> None:
        await self._sender.aclose()
        await self._receiver.aclose()

    def _send(
        self,
        wake: _Wake,
        *,
        through_position: LogPosition,
    ) -> Result[None, ObserverPublishFailure]:
        try:
            self._sender.send_nowait(wake)
        except WouldBlock:
            return Success(None)
        except ClosedResourceError as error:
            return Failure(
                ObserverPublishFailure(
                    location="schedule_service.ScheduleAdvanceSignal.publish",
                    reason=str(error) or type(error).__qualname__,
                    through_position=through_position,
                )
            )
        return Success(None)


class ScheduleService:
    """One structured task group owns exactly one nearest-deadline wait."""

    def __init__(
        self,
        *,
        context_id: ContextId,
        signal: ScheduleAdvanceSignal,
        reconciler: ScheduleReconciler,
        clock: ScheduleClock,
    ) -> None:
        self._context_id = context_id
        self._signal = signal
        self._reconciler = reconciler
        self._clock = clock

    async def run(self) -> None:
        generation = 0
        deadline_scope: anyio.CancelScope | None = None
        async with anyio.create_task_group() as task_group:
            try:
                next_due = await self._reconciler.reconcile(self._context_id)
                if next_due is not None:
                    generation += 1
                    deadline_scope = anyio.CancelScope()
                    task_group.start_soon(
                        self._wait_for_deadline,
                        next_due,
                        generation,
                        deadline_scope,
                    )
                while True:
                    try:
                        wake = await self._signal.receive()
                    except (ClosedResourceError, EndOfStream):
                        return
                    if (
                        wake.kind is _WakeKind.DEADLINE_ELAPSED
                        and wake.generation != generation
                    ):
                        continue
                    if deadline_scope is not None:
                        deadline_scope.cancel()
                    next_due = await self._reconciler.reconcile(self._context_id)
                    deadline_scope = None
                    if next_due is None:
                        continue
                    generation += 1
                    deadline_scope = anyio.CancelScope()
                    task_group.start_soon(
                        self._wait_for_deadline,
                        next_due,
                        generation,
                        deadline_scope,
                    )
            finally:
                if deadline_scope is not None:
                    deadline_scope.cancel()

    async def _wait_for_deadline(
        self,
        due_at: OccurredAt,
        generation: int,
        cancel_scope: anyio.CancelScope,
    ) -> None:
        with cancel_scope:
            await self._clock.wait_until(due_at)
        if not cancel_scope.cancel_called:
            self._signal.deadline_elapsed(generation)


__all__ = [
    "ScheduleAdvanceSignal",
    "ScheduleClock",
    "ScheduleReconciler",
    "ScheduleService",
    "SystemScheduleClock",
]
