"""Sole builder for the terminal Syscall Command and its owner-visible sibling.

Every durable terminal outcome — recorded by the owning Run, or settled by
restart reconciliation — is committed by one Command. When the operation was
requested through a Handle, that same Command carries the ``handle.ready``
Message its suspended owner resumes on. Building both here keeps one authority
for that pairing, so no settlement path can record a terminal outcome while
leaving its owner unnotified.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from perdura.abi.execution.source_version import SourceRead
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationRecord,
    SyscallError,
    SyscallResult,
)
from perdura.abi.notice.message_name import MessageName
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleCompletionWithError,
    HandleIdentityKind,
    HandlePublicIdentity,
    HandleReady,
)
from perdura.abi.tool.results import ShellExecutionInterval
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HANDLE_READY_SCHEMA_VERSION,
)
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_CANCELLED,
    RECORD_SYSCALL_FAILURE,
    RECORD_SYSCALL_OUTCOME_UNKNOWN,
    RECORD_SYSCALL_SUCCESS,
    RECORD_SYSCALL_TIMED_OUT,
    RecordSyscallCancelled,
    RecordSyscallFailure,
    RecordSyscallOutcomeUnknown,
    RecordSyscallSuccess,
    RecordSyscallTimedOut,
)
from perdura.primitive.identities import (
    CommandId,
    CommandName,
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    SchemaVersion,
)
from pydantic import JsonValue, TypeAdapter

_HANDLE_IDENTITY = TypeAdapter(HandlePublicIdentity)
_HANDLE_IDENTITY_KINDS = frozenset(kind.value for kind in HandleIdentityKind)

_FailureCommandModel = (
    type[RecordSyscallFailure]
    | type[RecordSyscallCancelled]
    | type[RecordSyscallTimedOut]
    | type[RecordSyscallOutcomeUnknown]
)

_FAILURE_COMMAND_BY_OUTCOME: Mapping[
    OperationOutcome, tuple[CommandName, _FailureCommandModel]
] = {
    OperationOutcome.FAILED: (RECORD_SYSCALL_FAILURE, RecordSyscallFailure),
    OperationOutcome.CANCELLED: (RECORD_SYSCALL_CANCELLED, RecordSyscallCancelled),
    OperationOutcome.TIMED_OUT: (RECORD_SYSCALL_TIMED_OUT, RecordSyscallTimedOut),
    OperationOutcome.OUTCOME_UNKNOWN: (
        RECORD_SYSCALL_OUTCOME_UNKNOWN,
        RecordSyscallOutcomeUnknown,
    ),
}

if frozenset(_FAILURE_COMMAND_BY_OUTCOME) | {OperationOutcome.SUCCEEDED} != frozenset(
    OperationOutcome
):
    raise ValueError(
        "kernel.operation.handle_terminal_command: every OperationOutcome that "
        "carries an error must name exactly one terminal Command; "
        f"mapped={sorted(outcome.value for outcome in _FAILURE_COMMAND_BY_OUTCOME)!r} "
        f"declared={sorted(outcome.value for outcome in OperationOutcome)!r}"
    )


def handle_public_identity(operation: OperationRecord) -> HandlePublicIdentity | None:
    """Return the public Handle identity an operation was requested for, if any.

    A Syscall carries a Handle identity exactly when an owning Run submitted it
    through a Handle; every other Syscall carries plain tool arguments and has
    no owner parked on ``handle.ready``.
    """

    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        return None
    identity = arguments.get("identity")
    if not isinstance(identity, dict):
        return None
    if identity.get("kind") not in _HANDLE_IDENTITY_KINDS:
        return None
    return _HANDLE_IDENTITY.validate_python(identity)


def settled_handle_ready(
    operation: OperationRecord,
    *,
    status: OperationOutcome,
    error_summary: str | None,
) -> HandleReady | None:
    """Derive the readiness fact a settled operation owes its owner, if any."""

    identity = handle_public_identity(operation)
    if identity is None or operation.run_id is None:
        return None
    return HandleReady(
        operation_id=operation.operation_id,
        context_id=operation.context_id,
        owner_run_id=operation.run_id,
        identity=identity,
        operation=operation.request.name,
        status=status,
        error_summary=error_summary,
    )


def terminal_syscall_command_name(
    *,
    operation_id: OperationId,
    status: OperationOutcome,
    terminal_payload: SyscallResult | SyscallError,
) -> CommandName:
    """Resolve the sole Command name one terminal outcome is recorded under.

    A caller that derives an idempotent command identity resolves the name here
    too, so the identity it derives can never name a different Command than the
    one ``terminal_syscall_command`` emits. An Operation has one outcome: a
    committed result is a success, and every other outcome carries its error.
    """

    if isinstance(terminal_payload, SyscallResult):
        if status is not OperationOutcome.SUCCEEDED:
            raise ValueError(
                "kernel.operation.handle_terminal_command."
                "terminal_syscall_command_name: a committed result is a success; "
                f"a failed outcome carries its error; operation_id={operation_id!r} "
                f"status={status.value!r}"
            )
        return RECORD_SYSCALL_SUCCESS
    if status is OperationOutcome.SUCCEEDED:
        raise ValueError(
            "kernel.operation.handle_terminal_command."
            "terminal_syscall_command_name: a terminal error cannot declare the "
            f"succeeded status; operation_id={operation_id!r} "
            f"error_code={terminal_payload.code!r}"
        )
    command_name, _ = _FAILURE_COMMAND_BY_OUTCOME[status]
    return command_name


def terminal_syscall_command(
    *,
    operation_id: OperationId,
    status: OperationOutcome,
    terminal_payload: SyscallResult | SyscallError,
    ready: HandleReady | None,
    command_id: CommandId,
    occurred_at: OccurredAt,
    shell_execution: ShellExecutionInterval | None = None,
    sources: tuple[SourceRead, ...] = (),
) -> Command:
    """Build the one Command that records a terminal outcome and notifies its owner."""

    command_name = terminal_syscall_command_name(
        operation_id=operation_id,
        status=status,
        terminal_payload=terminal_payload,
    )
    if ready is not None and ready.status is not status:
        raise ValueError(
            "kernel.operation.handle_terminal_command.terminal_syscall_command: "
            "handle.ready must state the outcome the Operation records; "
            f"operation_id={operation_id!r} recorded={status.value!r} "
            f"ready={ready.status.value!r}"
        )
    visible = _visible_emission(ready, command_id=command_id)
    message_id = derive_message_id(command_id, 0)
    if isinstance(terminal_payload, SyscallResult):
        return Command(
            command_id=command_id,
            name=command_name,
            data=RecordSyscallSuccess(
                operation_id=operation_id,
                result=terminal_payload,
                sources=sources,
                shell_execution=shell_execution,
                message_id=message_id,
                occurred_at=occurred_at,
                visible_name=visible.name,
                visible_schema_version=visible.schema_version,
                visible_message_id=visible.message_id,
                visible_payload=visible.payload,
            ),
        )
    _, command_model = _FAILURE_COMMAND_BY_OUTCOME[status]
    return Command(
        command_id=command_id,
        name=command_name,
        data=command_model(
            operation_id=operation_id,
            error=terminal_payload,
            shell_execution=shell_execution,
            message_id=message_id,
            occurred_at=occurred_at,
            visible_name=visible.name,
            visible_schema_version=visible.schema_version,
            visible_message_id=visible.message_id,
            visible_payload=visible.payload,
        ),
    )


def handle_completion_command(
    completion: HandleCompletion,
    *,
    context_id: ContextId,
    owner_run_id: RunId | None,
    command_id: CommandId,
    occurred_at: OccurredAt,
) -> Command:
    """Commit a Handle terminal; only a Run owner needs a readiness message."""
    if isinstance(completion, HandleCompletionWithError):
        payload = completion.error
        sources: tuple[SourceRead, ...] = ()
        error_summary = completion.error.agent_sentence
    else:
        payload = completion.result
        sources = completion.sources
        error_summary = None
    ready = (
        None
        if owner_run_id is None
        else HandleReady(
            operation_id=completion.operation_id,
            context_id=context_id,
            owner_run_id=owner_run_id,
            identity=completion.identity,
            operation=completion.operation,
            status=completion.status,
            error_summary=error_summary,
        )
    )
    return terminal_syscall_command(
        operation_id=completion.operation_id,
        status=completion.status,
        terminal_payload=payload,
        ready=ready,
        command_id=command_id,
        occurred_at=occurred_at,
        sources=sources,
    )


type TerminalSyscallPayload = (
    RecordSyscallSuccess
    | RecordSyscallFailure
    | RecordSyscallCancelled
    | RecordSyscallTimedOut
    | RecordSyscallOutcomeUnknown
)


def terminal_syscall_payload(command: Command) -> TerminalSyscallPayload:
    """Read a terminal command's exact operation and any visible sibling."""
    payload = command.data
    if command.name not in {
        RECORD_SYSCALL_SUCCESS,
        RECORD_SYSCALL_FAILURE,
        RECORD_SYSCALL_CANCELLED,
        RECORD_SYSCALL_TIMED_OUT,
        RECORD_SYSCALL_OUTCOME_UNKNOWN,
    } or not isinstance(
        payload,
        (
            RecordSyscallSuccess,
            RecordSyscallFailure,
            RecordSyscallCancelled,
            RecordSyscallTimedOut,
            RecordSyscallOutcomeUnknown,
        ),
    ):
        raise ValueError("Conditional settlement requires a terminal Handle command")
    return payload


def handle_completion_ready(command: Command) -> HandleReady:
    """Validate the existing terminal command's paired Handle readiness fact."""
    payload = terminal_syscall_payload(command)
    if payload.visible_name != HANDLE_READY:
        raise ValueError("Conditional settlement requires a terminal Handle command")
    ready = HandleReady.model_validate(payload.visible_payload)
    if ready.operation_id != payload.operation_id:
        raise ValueError("Handle completion and readiness name different operations")
    return ready


@dataclass(frozen=True)
class _VisibleEmission:
    """The owner-visible sibling a terminal command carries, or its absence."""

    name: MessageName | None
    schema_version: SchemaVersion | None
    message_id: MessageId | None
    payload: JsonValue


_NO_VISIBLE_EMISSION = _VisibleEmission(
    name=None,
    schema_version=None,
    message_id=None,
    payload={},
)


def _visible_emission(
    ready: HandleReady | None, *, command_id: CommandId
) -> _VisibleEmission:
    if ready is None:
        return _NO_VISIBLE_EMISSION
    return _VisibleEmission(
        name=HANDLE_READY,
        schema_version=HANDLE_READY_SCHEMA_VERSION,
        message_id=derive_message_id(command_id, 1),
        payload=ready.model_dump(mode="json"),
    )


__all__ = [
    "handle_completion_command",
    "handle_public_identity",
    "settled_handle_ready",
    "terminal_syscall_command",
    "terminal_syscall_command_name",
]
