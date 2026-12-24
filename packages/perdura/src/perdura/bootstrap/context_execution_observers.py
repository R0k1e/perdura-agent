"""Start execution after its canonical source observers and release it first.

Stopping execution settles what still runs, one CodeRun at a time, and starting
it settles what a killed Host left running. No inference is admitted meanwhile:
the first one admitted after a start claims every input those settlements left
pending, instead of one each.
"""

from dataclasses import dataclass
from typing import Protocol

from anyio import CancelScope, fail_after
from perdura.infra.runtime.stop_budget import unwind_seconds
from perdura.kernel.operation.stop_clock import SharedStopClock
from perdura.primitive.identities import ContextId


class ContextServices(Protocol):
    async def start(self, context_id: ContextId) -> None: ...
    async def stop(self, context_id: ContextId) -> None: ...


class AdmissionGate(Protocol):
    def hold_admission(self, context_id: ContextId) -> None: ...
    def release_admission(self, context_id: ContextId) -> None: ...


@dataclass(frozen=True)
class ContextExecutionObservers:
    observers: ContextServices
    execution: ContextServices
    cleanup_timeout_seconds: float
    stop_clock: SharedStopClock | None = None
    # Holds admission for the Context while its execution starts and stops.
    admission: AdmissionGate | None = None

    def __post_init__(self) -> None:
        if self.cleanup_timeout_seconds <= 0:
            raise ValueError("Context execution cleanup requires a positive timeout")

    async def start(self, context_id: ContextId) -> None:
        if self.admission is not None:
            # The observers dispatch as soon as they run. Execution admits once
            # it has settled what it found running.
            self.admission.hold_admission(context_id)
        try:
            await self.observers.start(context_id)
            await self.execution.start(context_id)
            if self.admission is not None:
                # Execution that already ran had nothing to settle.
                self.admission.release_admission(context_id)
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
        gate = self.admission
        if gate is not None:
            # A CodeRun the stop ends settles as interrupted; the next start
            # admits for all of them at once.
            gate.hold_admission(context_id)
        try:
            await self.execution.stop(context_id)
        finally:
            try:
                await self.observers.stop(context_id)
            finally:
                if gate is not None:
                    gate.release_admission(context_id)
