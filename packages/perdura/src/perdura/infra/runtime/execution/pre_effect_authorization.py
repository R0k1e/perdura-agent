"""Durable pre-effect authorization notes and their resume verdict.

The note is a syscall fact on the original operation. It is not a second queue.
A grant continues that operation once. A denial or a dead source settles it.
Another operation that asks for the same grant is not a replacement.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from enum import StrEnum, unique

from perdura.abi.execution.file_io import FileIOAction
from perdura.abi.execution.syscall import (
    OperationAuthorization,
    OperationAuthorizationState,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalTermination,
    PermissionRequest,
)
from perdura.abi.plugin.permission import PermissionRequirement
from perdura.kernel.communication.card_queries import approval_answer
from perdura.kernel.inbox.claims import calling_code
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    RecordOperation,
    RecordSyscallAuthorization,
)
from perdura.kernel.syscall.identity import derive_syscall_command_id
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

# These actions return or consume a descriptor that exists only in the caller
# process. The bytes of a Python write are a later action. Running open after
# that process is gone creates or truncates a file nobody finishes.
_CALLER_BOUND_FILE_ACTIONS = frozenset(
    {
        FileIOAction.OPEN,
        FileIOAction.PREPARE,
        FileIOAction.SNAPSHOT,
        FileIOAction.READ,
        FileIOAction.WRITE,
        FileIOAction.SEEK,
        FileIOAction.TRUNCATE,
        FileIOAction.CLOSE,
    }
)


def requested_requirements(
    permissions: tuple[PermissionRequest, ...],
) -> tuple[PermissionRequirement, ...]:
    return tuple(
        dict.fromkeys(
            requirement
            for permission in permissions
            for requirement in permission.requirements
        )
    )


def caller_bound_handle_operation(operation: OperationRecord) -> bool:
    """Whether this recorded call is one slice of a live file-handle session."""

    if operation.request.name != "file.python_io":
        return False
    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        return False
    action = arguments.get("action")
    if not isinstance(action, str):
        return False
    try:
        return FileIOAction(action) in _CALLER_BOUND_FILE_ACTIONS
    except ValueError:
        return False


def authorization_note_target(
    operation: OperationRecord,
    *,
    state: OperationAuthorizationState,
    request_message_ids: tuple[MessageId, ...],
    goal_epoch: int,
) -> tuple[tuple[MessageId, ...], int] | None:
    """The note to record, or none when this card is already the current wait.

    A later exact requirement replaces a grant. The same card is not reopened,
    so a stale grant cannot stand in for a different request.
    """

    current = operation.authorization
    if state is OperationAuthorizationState.AWAITING:
        if current is not None and current.request_message_ids == request_message_ids:
            return None
        return request_message_ids, goal_epoch
    if current is None:
        return request_message_ids, goal_epoch
    return current.request_message_ids, current.goal_epoch


def authorization_note_command(
    *,
    operation_id: OperationId,
    authorization: OperationAuthorization,
    occurred_at: OccurredAt,
) -> Command:
    identity = ",".join(str(item) for item in authorization.request_message_ids)
    stage = f"authorization-{authorization.state.value}:{identity}"
    command_id = derive_syscall_command_id(operation_id, stage)
    return Command(
        command_id=command_id,
        name=RECORD_OPERATION,
        data=RecordOperation(
            operation_id=operation_id,
            occurred_at=occurred_at,
            authorization=RecordSyscallAuthorization(
                operation_id=operation_id,
                authorization=authorization,
                message_id=derive_message_id(command_id, 0),
                occurred_at=occurred_at,
            ),
        ),
    )


async def note_authorization(
    submit: Callable[[Command], Awaitable[object]],
    *,
    operation: OperationRecord,
    state: OperationAuthorizationState,
    request_message_ids: tuple[MessageId, ...],
    goal_epoch: int,
    occurred_at: OccurredAt,
) -> None:
    """Record the wait or the grant while the effect has not started.

    An operation that already entered its provider is left alone: that wait is
    not pre-effect evidence, and a second note must not fail the call.
    """

    if operation.phase is not OperationPhase.REQUEST_COMMITTED:
        return
    authorization = OperationAuthorization(
        state=state,
        request_message_ids=request_message_ids,
        goal_epoch=goal_epoch,
    )
    if operation.authorization == authorization:
        return
    await submit(
        authorization_note_command(
            operation_id=operation.operation_id,
            authorization=authorization,
            occurred_at=occurred_at,
        )
    )


@unique
class AuthorizationVerdict(StrEnum):
    GRANTED = "granted"
    DENIED = "denied"
    KEPT_BLOCKED = "kept_blocked"
    CANCELLED = "cancelled"
    PENDING = "pending"


def approval_verdict(
    rows: RowReader, operation: OperationRecord
) -> AuthorizationVerdict:
    """The recorded operator decision, with cancellation distinct from denial."""

    authorization = operation.authorization
    if authorization is None:
        return AuthorizationVerdict.PENDING
    if authorization.state is OperationAuthorizationState.GRANTED:
        return AuthorizationVerdict.GRANTED
    pending = False
    for message_id in authorization.request_message_ids:
        body = approval_answer(rows, message_id)
        if body is None:
            pending = True
            continue
        if body.decision is ApprovalDecision.DENY:
            if body.termination is ApprovalTermination.KEEP_BLOCKED:
                return AuthorizationVerdict.KEPT_BLOCKED
            return (
                AuthorizationVerdict.CANCELLED
                if body.termination is ApprovalTermination.CANCEL
                else AuthorizationVerdict.DENIED
            )
    return AuthorizationVerdict.PENDING if pending else AuthorizationVerdict.GRANTED


def resume_allowed(rows: RowReader, operation: NativeOperationRecord) -> bool:
    """Whether a wait's Context, claim and goal can still continue it.

    The code that made the call may have ended. Lost Python is not resumed;
    the Operation itself is the durable caller. A paused, cancelled, closed or
    replaced goal is not.
    """

    return (
        operation.authorization is not None
        and operation.phase is OperationPhase.REQUEST_COMMITTED
        and calling_code(rows, operation) is not None
    )


__all__ = [
    "approval_verdict",
    "authorization_note_command",
    "authorization_note_target",
    "note_authorization",
    "resume_allowed",
]
