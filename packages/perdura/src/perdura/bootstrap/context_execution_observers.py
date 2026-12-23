"""Start execution after its canonical source observers and release it first.

Starting execution settles what a previous Host left running, and stopping it
settles what still runs. No inference is admitted meanwhile: the inference
admitted after a start claims every input those settlements left pending,
instead of one inference each.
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
    async def dispatch_pending_context_conversation(
        self, context_id: ContextId
    ) -> None: ...


@dataclass(frozen=True)
class ContextExecutionObservers:
    observers: ContextServices
    execution: ContextServices
    cleanup_timeout_seconds: float
    stop_clock: SharedStopClock | None = None
    # Holds admission for the Context while its execution starts or stops.
    admission: AdmissionGate | None = None

    def __post_init__(self) -> None:
        if self.cleanup_timeout_seconds <= 0:
            raise ValueError("Context execution cleanup requires a positive timeout")

    async def start(self, context_id: ContextId) -> None:
        gate = self.admission
        try:
            if gate is not None:
                gate.hold_admission(context_id)
            try:
                await self.observers.start(context_id)
                await self.execution.start(context_id)
            finally:
                if gate is not None:
                    gate.release_admission(context_id)
            if gate is not None:
                # What recovery committed was held back from admission, so
                # nothing else dispatches it.
                await gate.dispatch_pending_context_conversation(context_id)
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
