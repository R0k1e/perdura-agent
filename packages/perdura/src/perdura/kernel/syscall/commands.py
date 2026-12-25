"""Pure Syscall Command decisions for recording effects around one attempt.

A decider builds the Messages its Command commits. The registered command
decision validates their transitions through the canonical syscall reducer
before returning them to the append pipeline. Invalid commands become ordinary
Context refusals; an unexpected divergence during actual append reduction still
faults its writer.
"""

from __future__ import annotations

from typing import Annotated

from perdura.abi.execution.native_admission import NativeOperationAdmission
from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationOrigin,
    OperationOutcome,
    OperationRecord,
    OperationState,
    SyscallError,
    SyscallName,
    SyscallRequest,
    SyscallResult,
    require_run_id,
    validate_operation_run_owner,
)
from perdura.abi.notice.message import (
    ExternalProtocolData,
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
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.records import validate_native_source
from perdura.kernel.operation.result_storage import result_value_ref
from perdura.kernel.syscall.messages import (
    MESSAGE_BY_SETTLEMENT_OUTCOME,
    SYSCALL_AUTHORIZATION_NOTED,
    SYSCALL_CANCELLED,
    SYSCALL_EXECUTION_STARTED,
    SYSCALL_FAILED,
    SYSCALL_OUTCOME_UNKNOWN,
    SYSCALL_POSTPONED,
    SYSCALL_QUEUED,
    SYSCALL_REQUESTED,
    SYSCALL_SUCCEEDED,
    SYSCALL_TIMED_OUT,
    SyscallAuthorizationNoted,
    SyscallExecutionStarted,
    SyscallPostponed,
    SyscallQueued,
    SyscallRequested,
    SyscallSettledInError,
    SyscallSucceeded,
    reduce_syscall_message,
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
    SchemaVersion,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

RECORD_SYSCALL_REQUEST = CommandName("syscall.record_request")
RECORD_SYSCALL_AUTHORIZATION = CommandName("syscall.record_authorization")
RECORD_SYSCALL_EXECUTION_STARTED = CommandName("syscall.record_execution_started")
RECORD_SYSCALL_SUCCESS = CommandName("syscall.record_success")
RECORD_SYSCALL_FAILURE = CommandName("syscall.record_failure")
RECORD_SYSCALL_OUTCOME_UNKNOWN = CommandName("syscall.record_outcome_unknown")
RECORD_SYSCALL_TIMED_OUT = CommandName("syscall.record_timed_out")
RECORD_SYSCALL_CANCELLED = CommandName("syscall.record_cancelled")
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


def handle_started_command(
    operation_id: OperationId, occurred_at: OccurredAt
) -> Command:
    command_id = handle_command_id(operation_id, "execution-started")
    return Command(
        command_id=command_id,
        name=RECORD_SYSCALL_EXECUTION_STARTED,
        data=RecordSyscallExecutionStarted(
            operation_id=operation_id,
            message_id=derive_message_id(command_id, 0),
            occurred_at=occurred_at,
        ),
    )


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


class _VisibleSyscallTerminal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    message_id: MessageId
    occurred_at: OccurredAt
    shell_execution: ShellExecutionInterval | None = None
    visible_name: MessageName | None = None
    visible_schema_version: SchemaVersion | None = None
    visible_message_id: MessageId | None = None
    visible_payload: Annotated[
        JsonValue,
        ExternalProtocolData(protocol="syscall.visible-tool-result"),
    ] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_visible(self) -> _VisibleSyscallTerminal:
        _validate_visible_fields(self)
        return self


class RecordSyscallSuccess(_VisibleSyscallTerminal):
    result: SyscallResult
    sources: tuple[SourceRead, ...] = ()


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
    """A send that certainly did not arrive and waits for its next attempt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    error: DeliveryError
    next_attempt_at: OccurredAt


class RecordOperation(BaseModel):
    """Write one Operation's row: its request, its start and its end.

    One commit carries every stage that is known by then, so a call that does
    not stop for a person is requested and started together, and one that is
    refused or already finished is a single commit.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId
    occurred_at: OccurredAt
    request: RecordSyscallRequest | None = None
    queued: RecordSyscallQueued | None = None
    started: RecordSyscallExecutionStarted | None = None
    end: OperationEnd | OperationPostponed | None = None
    end_message_id: MessageId | None = None

    @model_validator(mode="after")
    def _one_operation(self) -> RecordOperation:
        if (self.end is None) is not (self.end_message_id is None):
            raise ValueError("An end requires its message id")
        stages = (self.request, self.queued, self.started)
        if self.end is None and not any(stages):
            raise ValueError("An Operation write requires a stage")
        if any(
            stage is not None and stage.operation_id != self.operation_id
            for stage in stages
        ):
            raise ValueError("An Operation write names one Operation")
        return self


class _RecordSyscallSettlementError(_VisibleSyscallTerminal):
    """Shared input shape of every non-success terminal Syscall Command."""

    error: SyscallError


class RecordSyscallFailure(_RecordSyscallSettlementError):
    """Record that the operation ran and refused."""


class RecordSyscallOutcomeUnknown(_RecordSyscallSettlementError):
    """Record that the effect may have run without a terminal result."""


class RecordSyscallTimedOut(_RecordSyscallSettlementError):
    """Record that the deadline expired before any external effect."""


class RecordSyscallCancelled(_RecordSyscallSettlementError):
    """Record that cancellation occurred before any external effect."""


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


def decide_record_success(
    command: RecordSyscallSuccess,
    state: OperationState,
    *,
    visible_payload: BaseModel | None = None,
) -> tuple[Message, ...]:
    operation = state.require(command.operation_id)
    message = _message(
        name=SYSCALL_SUCCEEDED,
        message_id=command.message_id,
        occurred_at=command.occurred_at,
        data=SyscallSucceeded(
            operation_id=command.operation_id,
            result=command.result,
            shell_execution=command.shell_execution,
            value_ref=result_value_ref(operation.request.name, command.result.value),
            sources=command.sources,
        ),
        caused_by=operation.request_message_id,
        content_authority=MessageAuthority.RUNTIME,
    )
    visible = _visible_message(
        command, state, internal=message, payload=visible_payload
    )
    return (message,) if visible is None else (message, visible)


def decide_record_operation(
    command: RecordOperation,
    state: OperationState,
    *,
    origin_is_active: bool,
) -> tuple[Message, ...]:
    """The facts of every stage this commit writes, each decided on the last."""

    messages: list[Message] = []

    def decided(facts: tuple[Message, ...]) -> None:
        nonlocal state
        for message in facts:
            state = reduce_syscall_message(state, message)
        messages.extend(facts)

    if command.request is not None:
        decided(
            decide_record_request(command.request, origin_is_active=origin_is_active)
        )
    if command.queued is not None:
        decided(
            (
                _message(
                    name=SYSCALL_QUEUED,
                    message_id=command.queued.message_id,
                    occurred_at=command.occurred_at,
                    data=SyscallQueued(
                        operation_id=command.operation_id,
                        deadline_at=command.queued.deadline_at,
                    ),
                    caused_by=state.require(command.operation_id).request_message_id,
                    content_authority=MessageAuthority.RUNTIME,
                ),
            )
        )
    if command.started is not None:
        decided(decide_record_execution_started(command.started, state))
    end, message_id = command.end, command.end_message_id
    if isinstance(end, OperationPostponed) and message_id is not None:
        operation = state.require(command.operation_id)
        decided(
            (
                _message(
                    name=SYSCALL_POSTPONED,
                    message_id=message_id,
                    occurred_at=command.occurred_at,
                    data=SyscallPostponed(
                        operation_id=command.operation_id,
                        error=end.error,
                        next_attempt_at=end.next_attempt_at,
                    ),
                    caused_by=operation.request_message_id,
                    content_authority=MessageAuthority.RUNTIME,
                ),
            )
        )
    elif isinstance(end, OperationEnd) and message_id is not None:
        operation = state.require(command.operation_id)
        decided(
            (
                _message(
                    name=SYSCALL_SUCCEEDED
                    if end.error is None
                    else MESSAGE_BY_SETTLEMENT_OUTCOME[end.outcome],
                    message_id=message_id,
                    occurred_at=command.occurred_at,
                    data=SyscallSettledInError(
                        operation_id=command.operation_id,
                        error=end.error,
                        shell_execution=end.shell_execution,
                    )
                    if end.result is None
                    else SyscallSucceeded(
                        operation_id=command.operation_id,
                        result=end.result,
                        shell_execution=end.shell_execution,
                        value_ref=result_value_ref(
                            operation.request.name, end.result.value
                        ),
                        sources=end.sources,
                    ),
                    caused_by=operation.request_message_id,
                    content_authority=MessageAuthority.RUNTIME,
                ),
            )
        )
    return tuple(messages)


def decide_record_authorization(
    command: RecordSyscallAuthorization,
    state: OperationState,
) -> tuple[Message, ...]:
    request_message_id = state.require(command.operation_id).request_message_id
    message = _message(
        name=SYSCALL_AUTHORIZATION_NOTED,
        message_id=command.message_id,
        occurred_at=command.occurred_at,
        data=SyscallAuthorizationNoted(
            operation_id=command.operation_id,
            authorization=command.authorization,
        ),
        caused_by=request_message_id,
        content_authority=MessageAuthority.RUNTIME,
    )
    return (message,)


def decide_record_execution_started(
    command: RecordSyscallExecutionStarted,
    state: OperationState,
) -> tuple[Message, ...]:
    request_message_id = state.require(command.operation_id).request_message_id
    message = _message(
        name=SYSCALL_EXECUTION_STARTED,
        message_id=command.message_id,
        occurred_at=command.occurred_at,
        data=SyscallExecutionStarted(
            operation_id=command.operation_id,
            returned_handle=command.returned_handle,
            deadline_at=command.deadline_at,
        ),
        caused_by=request_message_id,
        content_authority=MessageAuthority.RUNTIME,
    )
    return (message,)


def decide_record_failure(
    command: RecordSyscallFailure,
    state: OperationState,
    *,
    visible_payload: BaseModel | None = None,
) -> tuple[Message, ...]:
    return _decide_settlement_error(
        command,
        state,
        name=SYSCALL_FAILED,
        visible_payload=visible_payload,
    )


def decide_record_outcome_unknown(
    command: RecordSyscallOutcomeUnknown,
    state: OperationState,
    *,
    visible_payload: BaseModel | None = None,
) -> tuple[Message, ...]:
    return _decide_settlement_error(
        command,
        state,
        name=SYSCALL_OUTCOME_UNKNOWN,
        visible_payload=visible_payload,
    )


def decide_record_timed_out(
    command: RecordSyscallTimedOut,
    state: OperationState,
    *,
    visible_payload: BaseModel | None = None,
) -> tuple[Message, ...]:
    return _decide_settlement_error(
        command,
        state,
        name=SYSCALL_TIMED_OUT,
        visible_payload=visible_payload,
    )


def decide_record_cancelled(
    command: RecordSyscallCancelled,
    state: OperationState,
    *,
    visible_payload: BaseModel | None = None,
) -> tuple[Message, ...]:
    return _decide_settlement_error(
        command,
        state,
        name=SYSCALL_CANCELLED,
        visible_payload=visible_payload,
    )


def _decide_settlement_error(
    command: _RecordSyscallSettlementError,
    state: OperationState,
    *,
    name: MessageName,
    visible_payload: BaseModel | None,
) -> tuple[Message, ...]:
    request_message_id = state.require(command.operation_id).request_message_id
    message = _message(
        name=name,
        message_id=command.message_id,
        occurred_at=command.occurred_at,
        data=SyscallSettledInError(
            operation_id=command.operation_id,
            error=command.error,
            shell_execution=command.shell_execution,
        ),
        caused_by=request_message_id,
        content_authority=MessageAuthority.RUNTIME,
    )
    visible = _visible_message(
        command, state, internal=message, payload=visible_payload
    )
    return (message,) if visible is None else (message, visible)


def _validate_visible_fields(
    command: _VisibleSyscallTerminal,
) -> None:
    identity = (
        command.visible_name,
        command.visible_schema_version,
        command.visible_message_id,
    )
    if all(value is None for value in identity):
        if command.visible_payload != {}:
            raise ValueError(
                "internal syscall terminal requires an empty visible payload"
            )
        return
    if any(value is None for value in identity):
        raise ValueError(
            "syscall terminal visible emission requires name, schema_version, "
            "and message_id together"
        )
    if not isinstance(command.visible_payload, dict):
        raise ValueError("syscall terminal visible payload must be a JSON object")
    visible_name = str(command.visible_name)
    plugin_result = visible_name.startswith("plugin.") and visible_name.endswith(
        ".tool_result"
    )
    if not plugin_result and visible_name != "handle.ready":
        raise ValueError(
            "syscall terminal visible name must be plugin.<name>.tool_result or "
            "handle.ready; "
            f"name={command.visible_name!r}"
        )


def _visible_message(
    command: _VisibleSyscallTerminal,
    state: OperationState,
    *,
    internal: Message,
    payload: BaseModel | None,
) -> Message | None:
    if command.visible_name is None:
        return None
    if payload is None or command.visible_message_id is None:
        raise ValueError(
            "syscall.commands._visible_message requires a validated visible payload"
        )
    return _message(
        name=command.visible_name,
        message_id=command.visible_message_id,
        occurred_at=command.occurred_at,
        data=payload,
        caused_by=internal.meta.id,
        content_authority=state.require(command.operation_id).request.result_authority,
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
    "RECORD_SYSCALL_AUTHORIZATION",
    "RECORD_SYSCALL_CANCELLED",
    "RECORD_SYSCALL_EXECUTION_STARTED",
    "RECORD_SYSCALL_FAILURE",
    "RECORD_SYSCALL_OUTCOME_UNKNOWN",
    "RECORD_SYSCALL_REQUEST",
    "RECORD_SYSCALL_SUCCESS",
    "RECORD_SYSCALL_TIMED_OUT",
    "OperationEnd",
    "OperationPostponed",
    "RecordOperation",
    "RecordSyscallAuthorization",
    "RecordSyscallCancelled",
    "RecordSyscallExecutionStarted",
    "RecordSyscallFailure",
    "RecordSyscallOutcomeUnknown",
    "RecordSyscallQueued",
    "RecordSyscallRequest",
    "RecordSyscallSuccess",
    "RecordSyscallTimedOut",
    "decide_record_authorization",
    "decide_record_cancelled",
    "decide_record_execution_started",
    "decide_record_failure",
    "decide_record_operation",
    "decide_record_outcome_unknown",
    "decide_record_request",
    "decide_record_success",
    "decide_record_timed_out",
]
