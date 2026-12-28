"""The Commands that record a call: its request, its approval, start and end."""

from __future__ import annotations

from perdura.abi.execution.native_admission import NativeOperationAdmission
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationOrigin,
    OperationOutcome,
    OperationRecord,
    SyscallError,
    SyscallErrorCode,
    SyscallName,
    SyscallRequest,
    SyscallResult,
    require_run_id,
    validate_operation_run_owner,
)
from perdura.abi.tool.handle_ready import HandleOperationSubmission
from perdura.abi.tool.results import ShellExecutionInterval
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.delivery.models import DeliveryBreaker, DeliveryError
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.records import (
    validate_native_source,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    field_validator,
    model_validator,
)

RECORD_OPERATION = CommandName("operation.record")

# The Agent ended this call itself, so its end is no news to it.
CALL_TAKEN_BACK = SyscallErrorCode("call_taken_back")

# Nobody had decided when the only code that could use this call ended.
CODE_ENDED_BEFORE_APPROVAL = SyscallErrorCode("code_ended_before_approval")


class RecordSyscallRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    context_id: ContextId
    run_id: RunId | None
    origin: OperationOrigin
    request: SyscallRequest
    message_id: MessageId
    occurred_at: OccurredAt
    deadline_at: OccurredAt | None
    host_handle_source_operation_id: OperationId | None
    host_admission: NativeOperationAdmission | None = None
    host_source_operation_id: OperationId | None = None
    app_lineage: ContextLineage | None = None

    @field_validator("run_id")
    @classmethod
    def _validate_run_id(cls, value: RunId | None) -> RunId | None:
        return None if value is None else require_run_id(value)

    @model_validator(mode="after")
    def _validate_owner(self):
        validate_operation_run_owner(self.origin, self.run_id)
        validate_native_source(
            self.request.name,
            self.host_admission,
            self.host_source_operation_id,
            self.operation_id,
            handle_source_operation_id=self.host_handle_source_operation_id,
            context_id=self.context_id,
            run_id=self.run_id,
            origin=self.origin,
        )
        return self


def handle_command_id(operation_id: OperationId, transition: str) -> CommandId:
    return CommandId(f"handle:{operation_id}:{transition}")


def record_handle_request(
    source: OperationRecord,
    submission: HandleOperationSubmission,
    *,
    requested_at: OccurredAt,
) -> RecordSyscallRequest:
    """Build a durable Handle request with the exact recorded caller identity."""
    command_id = handle_command_id(submission.operation_id, "request")
    return RecordSyscallRequest(
        context_id=source.context_id,
        run_id=source.run_id,
        operation_id=submission.operation_id,
        origin=source.origin,
        request=SyscallRequest(
            name=SyscallName(submission.operation),
            result_authority=source.request.result_authority,
            tool_name=source.request.tool_name,
            invocation_key=source.request.invocation_key,
            arguments={"identity": submission.identity.model_dump(mode="json")},
        ),
        message_id=derive_message_id(command_id, 0),
        occurred_at=requested_at,
        deadline_at=(
            None
            if submission.timeout_seconds is None
            else OccurredAt(requested_at + submission.timeout_seconds)
        ),
        host_handle_source_operation_id=source.operation_id,
    )


class RecordSyscallExecutionStarted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    message_id: MessageId
    occurred_at: OccurredAt
    returned_handle: bool = False
    limit_seconds: float | None = None


class RecordSyscallQueued(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    message_id: MessageId
    limit_seconds: float | None


class RecordSyscallAuthorization(BaseModel):
    """Record that a person is being asked, or has granted, before any effect."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    authorization: OperationAuthorization
    message_id: MessageId
    occurred_at: OccurredAt


class OperationEnd(BaseModel):
    """How one Operation ended, whichever of the outcomes it is."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: OperationOutcome
    result: SyscallResult | None = None
    error: SyscallError | None = None
    sources: tuple[SourceRead, ...] = ()
    shell_execution: ShellExecutionInterval | None = None
    # The Agent ended the call itself, so its end is no news to it.
    taken_back: bool = False

    @model_validator(mode="after")
    def _one_payload(self) -> OperationEnd:
        succeeded = self.outcome is OperationOutcome.SUCCEEDED
        if succeeded is (self.result is None) or succeeded is (self.error is not None):
            raise ValueError("An Operation ends with its result or with its error")
        return self


class OperationPostponed(BaseModel):
    """A send that may be made again and waits for its next attempt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    error: DeliveryError
    next_attempt_at: OccurredAt


class RecordOperation(BaseModel):
    """Write one Operation's row: its request, its approval, start and end.

    One commit carries every stage that is known by then, so a call that does
    not stop for a person is requested and started together, and one that is
    refused or already finished is a single commit.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    occurred_at: OccurredAt
    request: RecordSyscallRequest | None = None
    authorization: RecordSyscallAuthorization | None = None
    queued: RecordSyscallQueued | None = None
    started: RecordSyscallExecutionStarted | None = None
    end: OperationEnd | OperationPostponed | None = None
    breaker: DeliveryBreaker | None = None
    end_message_id: MessageId | None = None

    @model_validator(mode="after")
    def _one_operation(self) -> RecordOperation:
        if (self.end is None) is not (self.end_message_id is None):
            raise ValueError("An end requires its message id")
        stages = (self.request, self.authorization, self.queued, self.started)
        if self.end is None and not any(stages):
            raise ValueError("An Operation write requires a stage")
        if any(
            stage is not None and stage.operation_id != self.operation_id
            for stage in stages
        ):
            raise ValueError("An Operation write names one Operation")
        return self


__all__ = [
    "RECORD_OPERATION",
    "OperationEnd",
    "OperationPostponed",
    "RecordOperation",
    "RecordSyscallAuthorization",
    "RecordSyscallExecutionStarted",
    "RecordSyscallQueued",
    "RecordSyscallRequest",
]
