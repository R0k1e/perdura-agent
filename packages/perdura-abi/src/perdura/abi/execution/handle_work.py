"""Work that goes on after a call has returned its Handle.

The runtime owns that work: it starts it, bounds it, cancels it and records its
one end on the Operation of the call. A driver states only what the work does.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol, runtime_checkable

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
    SyscallError,
)
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.host_ports import PermissionTargetEvidence
from perdura.abi.plugin.permission import (
    PUBLIC_PERMISSION_DISCLOSURE,
    FilesystemRefusalAliases,
    PermissionDisclosureContext,
    PermissionRequirement,
    RequestDisplay,
)
from perdura.abi.tool.results import ShellExecutionInterval
from pydantic import BaseModel


@dataclass(frozen=True)
class HandleWorkResult:
    """A result with the facts recorded beside it."""

    value: JsonValue
    shell_execution: ShellExecutionInterval | None = None
    # The pages and files this result was read from.
    sources: tuple[SourceRead, ...] = ()


@dataclass(frozen=True)
class HandleWork:
    """What a started call goes on with, and the fields its Handle is built from.

    A driver that still refuses the call raises before it returns this; from
    then on the call has its Handle, and what `run` returns or raises is the
    end the Handle reads. `run` is cancelled when the work is cancelled, passes
    its time or loses its Host; it stops what it started and records nothing.
    """

    handle: JsonObject
    run: Callable[[], Awaitable[JsonValue | HandleWorkResult]]
    # Words CANCELLED and TIMED_OUT for this work instead of the common sentence.
    stopped: Callable[[OperationOutcome], SyscallError] | None = None


type EffectDeparture = Callable[[], Awaitable[None]]
"""Commits the start of queued work. It raises when the work may not leave."""


@dataclass(frozen=True, kw_only=True)
class PreparedHandleWork:
    """The validated intent of a call that returns a Handle.

    It states exactly one of `begin` and `queue`.
    """

    provider_input: BaseModel
    requirements: tuple[PermissionRequirement, ...]
    # Takes what the work needs, once the call has started.
    begin: Callable[[StepKernelCtx], Awaitable[HandleWork]] | None = None
    # Puts the work in a queue. The call has not started until the work leaves
    # the queue: the driver awaits the departure once, right before it sends,
    # and sends nothing when the departure raises.
    queue: Callable[[StepKernelCtx, EffectDeparture], Awaitable[HandleWork]] | None = (
        None
    )
    # The time the work may take once the call has its Handle; None is no limit.
    timeout_seconds: float | None = None
    # A limit the work keeps itself, counted its own way. It is recorded for
    # people to read, and the runtime does not stop the work at it.
    kept_timeout_seconds: float | None = None
    target_evidence: tuple[PermissionTargetEvidence, ...] = ()
    ownership: tuple[PermissionRequirement, ...] = ()
    disclosure: PermissionDisclosureContext = PUBLIC_PERMISSION_DISCLOSURE
    refusal_aliases: FilesystemRefusalAliases = ()
    display: RequestDisplay | None = None
    release: Callable[[], None] | None = None

    def __post_init__(self) -> None:
        if (self.begin is None) is (self.queue is None):
            raise ValueError("Handle work either begins or is queued")
        if self.timeout_seconds is not None and self.kept_timeout_seconds is not None:
            raise ValueError("One side keeps the limit of Handle work")

    @property
    def stated_seconds(self) -> float | None:
        """The limit its record shows, whoever keeps it."""

        if self.timeout_seconds is not None:
            return self.timeout_seconds
        return self.kept_timeout_seconds

    async def invoke(self, ctx: StepKernelCtx) -> JsonValue:
        raise RuntimeError("Handle work begins only where the runtime owns it")

    def close(self) -> None:
        if self.release is not None:
            self.release()


class HandleWorkFailed(Exception):
    """The work ended without a result, for the reason the driver states.

    `outcome` is OUTCOME_UNKNOWN when the effect may have happened.
    `taken_back` says that the Agent ended the work itself, by a call that the
    driver carried out.
    """

    def __init__(
        self,
        error: SyscallError,
        *,
        outcome: OperationOutcome = OperationOutcome.FAILED,
        shell_execution: ShellExecutionInterval | None = None,
        taken_back: bool = False,
    ) -> None:
        if outcome is OperationOutcome.SUCCEEDED:
            raise ValueError("Failed Handle work cannot have succeeded")
        super().__init__(error.developer.summary)
        self.error = error
        self.outcome = outcome
        self.shell_execution = shell_execution
        self.taken_back = taken_back


class HandleWorkTimedOut(Exception):
    """The work passed the time its call allowed, or a limit of its own.

    `seconds` is None for a limit of its own. `certainty` is what the end leaves
    certain: queued work can run out of time before it starts.
    """

    def __init__(
        self,
        seconds: float | None,
        error: SyscallError | None,
        *,
        certainty: OperationOutcomeCertainty,
    ) -> None:
        after = "" if seconds is None else f" after {seconds:g} seconds"
        super().__init__(f"ran out of time{after}")
        self.error = error
        self.certainty = certainty


class EffectEntry(Protocol):
    """The two points of a call where the runtime takes over from its driver."""

    async def start(self, work: PreparedHandleWork | None) -> None:
        """Commit that the effect may begin, inside its admission hold."""
        ...

    async def queue(self, work: PreparedHandleWork) -> None:
        """Commit in the same hold that the call is admitted and not started."""
        ...

    def certainty(self, outcome: OperationOutcome) -> OperationOutcomeCertainty:
        """What this call leaves certain if it ends now with that outcome."""
        ...

    def hand_over(self, work: HandleWork) -> None:
        """Answer the call with its Handle; the effect goes on."""
        ...

    def measured(self, interval: ShellExecutionInterval) -> None:
        """State when the shell command of this call ran, for its end."""
        ...

    def taken_back(self) -> None:
        """State that the Agent ended the work of this call itself."""
        ...

    def read_from(self, sources: tuple[SourceRead, ...]) -> None:
        """State what the result of this call was read from, for its end."""
        ...


@runtime_checkable
class HandleWorkCancellation(Protocol):
    async def cancel_handle_work(self, operation_id: OperationId) -> bool:
        """End running Handle work as cancelled; False when it had ended."""
        ...


def handle_token(operation_id: OperationId) -> str:
    """A short name for this work, the same each time it is derived."""

    return sha256(str(operation_id).encode()).hexdigest()[:12]


__all__ = [
    "EffectDeparture",
    "EffectEntry",
    "HandleWork",
    "HandleWorkCancellation",
    "HandleWorkFailed",
    "HandleWorkResult",
    "HandleWorkTimedOut",
    "PreparedHandleWork",
    "handle_token",
]
