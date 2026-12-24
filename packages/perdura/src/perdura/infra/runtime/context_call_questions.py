"""What a Context's rows say about one recorded call, asked before it acts.

Each question refuses with `ContextAccessDenied`. It refuses early and in clear
words; a Command decides again on the rows of its own transaction.
"""

from __future__ import annotations

from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    SyscallName,
)
from perdura.abi.json import JsonObject, validate_json_object_projection
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.kernel.context.call_source import require_live_call
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.rows import OPERATION, context_of
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId, OperationId

_LIFECYCLE = SyscallName("im.setup.lifecycle")
_BEGIN = SyscallName("im.setup.begin")
_REFRESH = SyscallName("im.setup.refresh")

# An effect may begin only in the second; preparation runs in both.
EXECUTING = frozenset({OperationPhase.EXECUTING})
UNSETTLED = frozenset({OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING})


def live_call(
    rows: RowReader, caller: ContextCaller, phases: frozenset[OperationPhase]
) -> NativeOperationRecord:
    """The call `caller` names, while it may still act in one of `phases`."""

    operation = _own_call(rows, caller)
    if operation is None:
        raise ContextAccessDenied("Context call does not own its recorded operation")
    if operation.phase not in phases:
        raise ContextAccessDenied(
            "Context call operation is not executing"
            if phases == EXECUTING
            else "Context call operation is not live"
        )
    if caller.run_id is not None:
        # Only a Run a released build recorded names one, and it has ended.
        raise ContextAccessDenied("Context call Run is not executing")
    _require_live_source(rows, operation, require_interactive=False)
    return operation


def authorizing_call(
    rows: RowReader, caller: ContextCaller, *, asks_for_a_decision: bool
) -> NativeOperationRecord:
    """The call an approval card or its note is written for."""

    operation = _own_call(rows, caller)
    if operation is None or operation.phase not in UNSETTLED:
        raise ContextAccessDenied(
            "Authorization command requires its unsettled operation"
        )
    _require_live_source(rows, operation, require_interactive=asks_for_a_decision)
    return operation


def live_im_setup(
    rows: RowReader,
    context_id: ContextId,
    lifecycle_operation_id: OperationId,
    session_id: str,
) -> tuple[NativeOperationRecord, NativeOperationRecord]:
    """The pending IM setup that may still finish, and the call that began it."""

    if context_of(rows).context_id != context_id:
        raise ContextAccessDenied("IM setup continuation crossed Context scope")
    lifecycle = rows.get(OPERATION, str(lifecycle_operation_id))
    arguments = (
        None
        if lifecycle is None
        else _arguments(lifecycle, location="IM setup lifecycle continuation")
    )
    if (
        lifecycle is None
        or arguments is None
        or lifecycle.phase is not OperationPhase.EXECUTING
        or not _is_lifecycle(lifecycle, arguments, context_id, session_id)
    ):
        raise ContextAccessDenied(
            "IM setup continuation requires its exact executing lifecycle"
        )
    source_id = arguments.get("source_operation_id")
    source = rows.get(OPERATION, source_id) if isinstance(source_id, str) else None
    source = _setup_source(lifecycle, source, context_id, session_id)
    if lifecycle.run_id is not None:
        # Only a Run a released build recorded names one, and it has ended.
        raise ContextAccessDenied(
            "IM setup continuation is outside its live source Run attempt"
        )
    # Code started it: it goes on while its Context is open and goes on with
    # the same goal, after the code ended.
    _require_live_source(rows, lifecycle, require_interactive=False)
    return lifecycle, source


def finished_im_setup(
    rows: RowReader,
    context_id: ContextId,
    lifecycle_operation_id: OperationId,
    session_id: str,
) -> NativeOperationRecord | None:
    """The same setup once it succeeded, or None while it has not."""

    lifecycle = rows.get(OPERATION, str(lifecycle_operation_id))
    if lifecycle is None:
        return None
    arguments = _arguments(lifecycle, location="IM setup lifecycle receipt")
    if (
        not _is_lifecycle(lifecycle, arguments, context_id, session_id)
        or lifecycle.outcome is not OperationOutcome.SUCCEEDED
        or lifecycle.terminal_message_id is None
    ):
        return None
    return lifecycle


def im_setup_profile_name(lifecycle: NativeOperationRecord) -> str:
    """The profile a finished setup was made for."""

    name = _arguments(lifecycle, location="IM setup replay profile").get("name")
    if not isinstance(name, str) or not name.strip():
        raise ContextAccessDenied("IM setup replay has no canonical profile target")
    return name


def _own_call(rows: RowReader, caller: ContextCaller) -> NativeOperationRecord | None:
    operation = rows.get(OPERATION, str(caller.operation_id))
    if (
        operation is None
        or operation.context_id != caller.context_id
        or operation.run_id != caller.run_id
    ):
        return None
    return operation


def _is_lifecycle(
    operation: NativeOperationRecord,
    arguments: JsonObject,
    context_id: ContextId,
    session_id: str,
) -> bool:
    return (
        operation.context_id == context_id
        and operation.request.name == _LIFECYCLE
        and arguments.get("kind") == "im_setup_lifecycle"
        and arguments.get("session_id") == session_id
    )


def _setup_source(
    lifecycle: NativeOperationRecord,
    source: NativeOperationRecord | None,
    context_id: ContextId,
    session_id: str,
) -> NativeOperationRecord:
    """The setup goes on only for the call that began or refreshed it."""

    arguments = (
        None
        if source is None
        else _arguments(source, location="IM setup source operation")
    )
    if (
        source is None
        or arguments is None
        or source.context_id != context_id
        or source.run_id != lifecycle.run_id
        or source.origin != lifecycle.origin
        or source.request.name not in {_BEGIN, _REFRESH}
        or source.outcome not in {None, OperationOutcome.SUCCEEDED}
    ):
        raise ContextAccessDenied(
            "IM setup continuation does not match its source operation"
        )
    begins = source.request.name == _BEGIN
    tool = source.request.tool_name or ""
    if (
        tool != lifecycle.request.tool_name
        or not tool.startswith("comms.")
        or not tool.endswith(".setup.begin" if begins else ".setup.refresh")
    ):
        raise ContextAccessDenied(
            "IM setup continuation does not match its provider Tool"
        )
    if begins and arguments.get("scope") != "context":
        raise ContextAccessDenied(
            "IM setup continuation cannot write outside its own Context"
        )
    if not begins and arguments.get("session_id") != session_id:
        raise ContextAccessDenied("IM setup refresh does not match its exact session")
    return source


def _require_live_source(
    rows: RowReader, operation: NativeOperationRecord, *, require_interactive: bool
) -> None:
    try:
        require_live_call(
            rows,
            operation,
            goal_epoch=context_of(rows).permission_goal_epoch,
            require_interactive=require_interactive,
        )
    except (ContextCommandRefused, LookupError, TypeError, ValueError) as error:
        raise ContextAccessDenied(
            "Authorization command has no live originating operation"
        ) from error


def _arguments(operation: NativeOperationRecord, *, location: str) -> JsonObject:
    try:
        return validate_json_object_projection(
            operation.request.arguments, location=location
        )
    except ValueError as error:
        raise ContextAccessDenied(
            f"{location} arguments are not a JSON object"
        ) from error


__all__ = [
    "EXECUTING",
    "UNSETTLED",
    "authorizing_call",
    "finished_im_setup",
    "im_setup_profile_name",
    "live_call",
    "live_im_setup",
]
