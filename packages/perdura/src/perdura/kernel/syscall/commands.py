"""Pure Syscall Command decisions for recording effects around one attempt.

A decider builds the Messages its Command commits. The registered command
decision validates their transitions through the canonical syscall reducer
before returning them to the append pipeline. Invalid commands become ordinary
Context refusals; an unexpected divergence during actual append reduction still
faults its writer.
"""

from __future__ import annotations

from collections.abc import Iterator

from perdura.abi.execution.native_admission import NativeOperationAdmission
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationOrigin,
    OperationOutcome,
    OperationRecord,
    SyscallError,
    SyscallName,
    SyscallRequest,
    SyscallResult,
    require_run_id,
    validate_operation_run_owner,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.tool.handle_ready import HandleOperationSubmission
from perdura.abi.tool.results import ShellExecutionInterval
from perdura.kernel.context.resolution import ContextLineage
from perdura.kernel.delivery.models import DeliveryError
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.records import (
    NativeOperationRecord,
    validate_native_source,
)
from perdura.kernel.operation.result_storage import result_value_ref
from perdura.kernel.syscall.messages import (
    MESSAGE_BY_SETTLEMENT_OUTCOME,
    SYSCALL_AUTHORIZATION_NOTED,
    SYSCALL_EXECUTION_STARTED,
    SYSCALL_POSTPONED,
    SYSCALL_QUEUED,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
    SyscallAuthorizationNoted,
    SyscallExecutionStarted,
    SyscallPostponed,
    SyscallQueued,
    SyscallRequested,
    SyscallSettledInError,
    SyscallSucceeded,
    operation_after,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    field_validator,
    model_validator,
)

RECORD_OPERATION = CommandName("operation.record")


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
    admission: NativeOperationAdmission | None,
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
        host_admission=admission,
        host_handle_source_operation_id=source.operation_id,
        host_source_operation_id=None if admission is None else source.operation_id,
    )


class RecordSyscallExecutionStarted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    message_id: MessageId
    occurred_at: OccurredAt
    returned_handle: bool = False
    deadline_at: OccurredAt | None = None


class RecordSyscallQueued(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    message_id: MessageId
    deadline_at: OccurredAt | None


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


def decide_record_request(
    command: RecordSyscallRequest,
    *,
    origin_is_active: bool,
) -> tuple[Message, ...]:
    if not origin_is_active:
        raise ValueError(
            "syscall.commands.decide_record_request: request requires an active "
            "Step, Code, or Event origin; "
            f"run_id={command.run_id!r} origin={command.origin!r}"
        )
    message = _message(
        name=SYSCALL_REQUESTED,
        message_id=command.message_id,
        occurred_at=command.occurred_at,
        data=SyscallRequested(
            operation_id=command.operation_id,
            context_id=command.context_id,
            run_id=command.run_id,
            origin=command.origin,
            request=command.request,
            deadline_at=command.deadline_at,
            host_admission=command.host_admission,
            host_source_operation_id=command.host_source_operation_id,
            host_handle_source_operation_id=command.host_handle_source_operation_id,
        ),
        caused_by=None,
        content_authority=MessageAuthority.RUNTIME,
    )
    return (message,)


def operation_stages(
    command: RecordOperation, held: NativeOperationRecord | None
) -> Iterator[tuple[Message, NativeOperationRecord]]:
    """The fact of every stage this commit writes, and the Operation after it.

    Whether the caller may request it is not asked here: that needs its Context.
    """

    def after(
        name: MessageName, message_id: MessageId, data: BaseModel
    ) -> tuple[Message, NativeOperationRecord]:
        nonlocal held
        message = _message(
            name=name,
            message_id=message_id,
            occurred_at=command.occurred_at,
            data=data,
            caused_by=None if held is None else held.request_message_id,
            content_authority=MessageAuthority.RUNTIME,
        )
        held = operation_after(held, message)
        return message, held

    if command.request is not None:
        (requested,) = decide_record_request(command.request, origin_is_active=True)
        held = operation_after(held, requested)
        yield requested, held
    if command.authorization is not None:
        yield after(
            SYSCALL_AUTHORIZATION_NOTED,
            command.authorization.message_id,
            SyscallAuthorizationNoted(
                operation_id=command.operation_id,
                authorization=command.authorization.authorization,
            ),
        )
    if command.queued is not None:
        yield after(
            SYSCALL_QUEUED,
            command.queued.message_id,
            SyscallQueued(
                operation_id=command.operation_id,
                deadline_at=command.queued.deadline_at,
            ),
        )
    if command.started is not None:
        yield after(
            SYSCALL_EXECUTION_STARTED,
            command.started.message_id,
            SyscallExecutionStarted(
                operation_id=command.operation_id,
                returned_handle=command.started.returned_handle,
                deadline_at=command.started.deadline_at,
            ),
        )
    end, message_id = command.end, command.end_message_id
    if end is None or message_id is None:
        return
    if held is None:
        raise LookupError(f"Operation not found: {command.operation_id}")
    if isinstance(end, OperationPostponed):
        yield after(
            SYSCALL_POSTPONED,
            message_id,
            SyscallPostponed(
                operation_id=command.operation_id,
                error=end.error,
                next_attempt_at=end.next_attempt_at,
            ),
        )
    elif end.error is not None:
        yield after(
            MESSAGE_BY_SETTLEMENT_OUTCOME[end.outcome],
            message_id,
            SyscallSettledInError(
                operation_id=command.operation_id,
                error=end.error,
                shell_execution=end.shell_execution,
            ),
        )
    elif end.result is not None:
        yield after(
            SYSCALL_SUCCEEDED,
            message_id,
            SyscallSucceeded(
                operation_id=command.operation_id,
                result=end.result,
                shell_execution=end.shell_execution,
                value_ref=result_value_ref(held.request.name, end.result.value),
                sources=end.sources,
            ),
        )


def _message(
    *,
    name: MessageName,
    message_id: MessageId,
    occurred_at: OccurredAt,
    data: BaseModel,
    caused_by: MessageId | None,
    content_authority: MessageAuthority,
) -> Message:
    return Message(
        meta=MessageMeta(
            id=message_id,
            name=name,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                component_id=RuntimeComponentId("actor:syscall"),
                content_authority=content_authority,
            ),
            at=occurred_at,
            caused_by=caused_by,
        ),
        data=data,
    )


__all__ = [
    "RECORD_OPERATION",
    "OperationEnd",
    "OperationPostponed",
    "RecordOperation",
    "RecordSyscallAuthorization",
    "RecordSyscallExecutionStarted",
    "RecordSyscallQueued",
    "RecordSyscallRequest",
    "decide_record_request",
    "operation_stages",
]
