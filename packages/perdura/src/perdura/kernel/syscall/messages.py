"""The facts a call of the log states. Its Operation row holds the call itself."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationOrigin,
    OperationOutcome,
    SyscallName,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.abi.tool.handle_ready import HandlePublicIdentity
from perdura.kernel.delivery.models import DeliveryError
from perdura.kernel.inbox.request_source import (
    InputFact,
    RequestSource,
    RequestSourceKind,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId, OccurredAt, OperationId, RunId
from pydantic import BaseModel, ConfigDict, Field

SYSCALL_REQUESTED = parse_message_name("syscall.requested")
SYSCALL_AUTHORIZATION_NOTED = parse_message_name("syscall.authorization_noted")
SYSCALL_QUEUED = parse_message_name("syscall.queued")
SYSCALL_EXECUTION_STARTED = parse_message_name("syscall.execution_started")
SYSCALL_POSTPONED = parse_message_name("syscall.postponed")
SYSCALL_SUCCEEDED = parse_message_name("syscall.succeeded")
SYSCALL_FAILED = parse_message_name("syscall.failed")
SYSCALL_OUTCOME_UNKNOWN = parse_message_name("syscall.outcome_unknown")
SYSCALL_TIMED_OUT = parse_message_name("syscall.timed_out")
SYSCALL_CANCELLED = parse_message_name("syscall.cancelled")


class SyscallRequested(BaseModel):
    """A call was asked for. Its row holds what was asked."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    origin: OperationOrigin
    name: SyscallName

    @classmethod
    def of(cls, operation: NativeOperationRecord) -> SyscallRequested:
        return cls(
            operation_id=operation.operation_id,
            origin=operation.origin,
            name=operation.request.name,
        )


class SettledHandleReadiness(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    identity: HandlePublicIdentity
    context_id: ContextId
    owner_run_id: RunId
    operation: str = Field(min_length=1)
    content_authority: MessageAuthority
    # What went wrong, unless the call succeeded.
    error_summary: str | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SyscallEnded(InputFact):
    """A call ended. The Message name says how, and its row holds the rest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    # Only released builds told a Run of a ready Handle here.
    handle_ready: SettledHandleReadiness | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @property
    def goes_on_from(self) -> RequestSource:
        return RequestSource(kind=RequestSourceKind.CALL, key=str(self.operation_id))


class SyscallExecutionStarted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    # The calling code gets a Handle and this work goes on after it, until this
    # deadline. Any other call ends with its reply.
    returned_handle: bool = Field(default=False, exclude_if=lambda value: not value)
    deadline_at: OccurredAt | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class SyscallQueued(BaseModel):
    """The calling code gets a Handle of work that has not left yet.

    The phase stays REQUEST_COMMITTED: a Host that stops now sent nothing.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    deadline_at: OccurredAt | None


class SyscallPostponed(BaseModel):
    """An outbound send certainly did not arrive and is tried again later."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    error: DeliveryError
    next_attempt_at: OccurredAt


class SyscallAuthorizationNoted(BaseModel):
    """Pre-effect authorization evidence. The phase stays REQUEST_COMMITTED."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    authorization: OperationAuthorization


END_MESSAGE_NAMES: Mapping[OperationOutcome, MessageName] = {
    OperationOutcome.SUCCEEDED: SYSCALL_SUCCEEDED,
    OperationOutcome.FAILED: SYSCALL_FAILED,
    OperationOutcome.OUTCOME_UNKNOWN: SYSCALL_OUTCOME_UNKNOWN,
    OperationOutcome.TIMED_OUT: SYSCALL_TIMED_OUT,
    OperationOutcome.CANCELLED: SYSCALL_CANCELLED,
}
if frozenset(END_MESSAGE_NAMES) != frozenset(OperationOutcome):
    raise ValueError(
        "kernel.syscall.messages: every OperationOutcome must have its Message name; "
        f"named={sorted(outcome.value for outcome in END_MESSAGE_NAMES)!r} "
        f"declared={sorted(outcome.value for outcome in OperationOutcome)!r}"
    )

OUTCOME_BY_END_NAME: Mapping[MessageName, OperationOutcome] = {
    name: outcome for outcome, name in END_MESSAGE_NAMES.items()
}

# Every Message that ends a recorded call.
CALL_END_MESSAGE_NAMES: frozenset[MessageName] = frozenset(OUTCOME_BY_END_NAME)


__all__ = [
    "CALL_END_MESSAGE_NAMES",
    "END_MESSAGE_NAMES",
    "OUTCOME_BY_END_NAME",
    "SYSCALL_AUTHORIZATION_NOTED",
    "SYSCALL_CANCELLED",
    "SYSCALL_EXECUTION_STARTED",
    "SYSCALL_FAILED",
    "SYSCALL_OUTCOME_UNKNOWN",
    "SYSCALL_POSTPONED",
    "SYSCALL_QUEUED",
    "SYSCALL_REQUESTED",
    "SYSCALL_SUCCEEDED",
    "SYSCALL_TIMED_OUT",
    "SettledHandleReadiness",
    "SyscallAuthorizationNoted",
    "SyscallEnded",
    "SyscallExecutionStarted",
    "SyscallPostponed",
    "SyscallQueued",
    "SyscallRequested",
]
