"""Record a call as one Operation row, and write what its end causes.

One Command writes every stage of a call. The end of a call gives back or
consumes the input it held, clears the WorkItem waits on it, and becomes an
input of the Agent when no code awaits it any more. All of that is one
transaction with the end itself.
"""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_owned_operations import (
    InteractionOperation,
    OperationOperation,
)
from perdura.abi.execution.syscall import (
    AppPortOperationOrigin,
    CodeRunOperationOrigin,
    HostOperationOrigin,
    OperationOutcome,
    OperationPhase,
)
from perdura.abi.tool.communication_message import AWAIT_MESSAGE_REPLY
from perdura.kernel.communication.messages import delivery_provider_name
from perdura.kernel.context.app_shell import (
    app_shell_request_matches,
    binding_for_app_origin,
)
from perdura.kernel.context.code_run_state import CodeRunClaim
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.delegation import AWAIT_WORK_COMPLETION
from perdura.kernel.context.rows import (
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    GROUNDED_WRITE_VERSION,
    OPERATION,
    WORK_ITEM,
    ContextTransaction,
    context_of,
    context_record,
)
from perdura.kernel.context.value_index import ResultBodyValue
from perdura.kernel.context.work.operations import operation_work_item_id
from perdura.kernel.context.work.records import WorkWaitKind
from perdura.kernel.context.work.wait_rows import end_waits
from perdura.kernel.delivery.send_rows import tell_sender
from perdura.kernel.delivery.sends import send_of
from perdura.kernel.execution.grounded_write_gate import (
    merge_grounded_write_versions,
    operation_grounded_write_versions,
)
from perdura.kernel.inbox.claims import (
    call_end_wakes,
    calling_code,
    claimed_answer,
    consume_returned_input,
    end_inputs,
    end_told_of,
    ended_by_cancel,
    goal_revision,
    receive_own_fact,
    release_answer,
    take_awaited_input,
)
from perdura.kernel.messaging.row_commands import RowCommand, row_command
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.commands import (
    RECORD_OPERATION,
    OperationEnd,
    RecordOperation,
    RecordSyscallRequest,
)
from perdura.kernel.syscall.messages import SyscallEnded
from perdura.kernel.syscall.stages import operation_stages
from perdura.primitive.identities import CommandName, MessageId


def record_operation(tx: ContextTransaction, data: RecordOperation) -> None:
    """Write the stages of a call this commit carries, and what they cause.

    Another Command that starts or ends a call calls this in its transaction.
    """

    if data.request is not None:
        _require_live_caller(tx, data.request, ended=data.end is not None)
    held = tx.get(OPERATION, str(data.operation_id))
    # A Handle stands for queued work, which leaves its queue without its code.
    has_handle = held is not None and held.returned_handle
    # One commit may request and start a call: each stage after keeps the position.
    requested_at = None if held is None else held.request_position
    for message, operation in operation_stages(data, held):
        position = tx.append(message)
        if held is None and operation.request.name == AWAIT_WORK_COMPLETION:
            requested_at = position
        if requested_at is not None:
            operation = operation.model_copy(update={"request_position": requested_at})
        tx.put(operation)
        if held is None:
            take_awaited_input(tx, operation)
        held = operation
    if held is None:
        return
    tx.index_values(held)
    if data.breaker is not None:
        if (
            data.end is None
            or held.delivery is None
            or delivery_provider_name(held.delivery.provider_target)
            != data.breaker.provider
        ):
            raise ValueError(
                "A provider pause requires the end of its delivery attempt"
            )
        tx.put(data.breaker)
    if isinstance(data.end, OperationEnd):
        _write_end(tx, held, data.end)
    elif data.queued is not None or data.started is not None:
        _require_live_source(tx, held, has_handle=has_handle)


def _reports_by_itself(
    rows: RowReader, operation: NativeOperationRecord, end: OperationEnd
) -> bool:
    """Whether the end of a call is news to the Agent whose code made it.

    The settlement of code names every call that ended with it or before it, so
    only a call that goes on after its code is told by itself: one with a
    Handle, or one that waited for an approval.
    """

    origin = operation.origin
    return (
        isinstance(origin, CodeRunOperationOrigin)
        and not end.taken_back
        and (
            operation.returned_handle
            or (operation.run_id is None and operation.authorization is not None)
        )
        and rows.get(CODE_RUN_CLAIM, str(origin.claim_message_id)) is None
        and call_end_wakes(rows, operation, origin)
    )


def outlived_its_code(rows: RowReader, operation: NativeOperationRecord) -> bool:
    """Whether a call waited for an approval and its code has ended by now."""

    origin = operation.origin
    return (
        isinstance(origin, CodeRunOperationOrigin)
        and operation.run_id is None
        and operation.authorization is not None
        and rows.get(CODE_RUN_CLAIM, str(origin.claim_message_id)) is None
    )


def calls_left_by_code(rows: RowReader) -> tuple[NativeOperationRecord, ...]:
    """The calls that still wait for an approval after their code ended."""

    return tuple(
        operation
        for operation in rows.where(OPERATION, *OPERATION.unfinished)
        if operation.phase is OperationPhase.REQUEST_COMMITTED
        and outlived_its_code(rows, operation)
    )


def _write_end(
    tx: ContextTransaction, operation: NativeOperationRecord, end: OperationEnd
) -> None:
    if operation.outcome is OperationOutcome.SUCCEEDED:
        _keep_result(tx, operation)
        _consume_input(tx, operation)
    if context_of(tx).lifecycle is ContextLifecycle.OPEN and _reports_by_itself(
        tx, operation, end
    ):
        receive_own_fact(tx, SyscallEnded(operation_id=operation.operation_id))
    if (send := send_of(operation)) is not None:
        tell_sender(tx, send)
    # A wait lost with its process keeps its answer until its code settles.
    if operation.outcome not in {
        OperationOutcome.SUCCEEDED,
        OperationOutcome.OUTCOME_UNKNOWN,
    }:
        release_answer(tx, operation)
    end_waits(tx, WorkWaitKind.OPERATION, str(operation.operation_id))
    end_inputs(tx)


def _keep_result(tx: ContextTransaction, operation: NativeOperationRecord) -> None:
    """Index the stored result, the files it wrote and the WorkItem it changed."""

    if operation.value_ref is not None:
        tx.put(ResultBodyValue.of(operation.value_ref.blob))
    for version in operation_grounded_write_versions(operation):
        held = tx.get(GROUNDED_WRITE_VERSION, *GROUNDED_WRITE_VERSION.identity(version))
        tx.put(
            *merge_grounded_write_versions(() if held is None else (held,), (version,))
        )
    changed, origin = operation_work_item_id(operation), operation.origin
    if (
        changed is None
        or not isinstance(origin, CodeRunOperationOrigin)
        or tx.get(WORK_ITEM, str(changed)) is None
    ):
        return
    claim = tx.get(CODE_RUN_CLAIM, str(origin.claim_message_id))
    record = None if claim is None else tx.get(CODE_RUN_RECORD, str(claim.code_run_id))
    if record is not None and changed not in record.work_item_ids:
        tx.put(
            record.model_copy(
                update={"work_item_ids": (*record.work_item_ids, changed)}
            )
        )


def _consume_input(tx: ContextTransaction, operation: NativeOperationRecord) -> None:
    """Keep the call whose result returned an input as its consumer."""

    value = operation.succeeded_result.value
    if operation.request.name == OperationOperation.RESULT_READ.value:
        if value is None:
            # It stopped waiting before the call ended.
            release_answer(tx, operation)
        elif (told := end_told_of(tx, operation)) is not None:
            consume_returned_input(tx, operation, told.source_message_id)
        return
    if not isinstance(operation.origin, CodeRunOperationOrigin) or not isinstance(
        value, dict
    ):
        return
    if operation.request.name == AWAIT_MESSAGE_REPLY:
        answer = claimed_answer(tx, operation.operation_id)
        if answer is None or answer.message_id != value.get("message_id"):
            raise ValueError("Recorded CodeRun reply must be the input its wait took")
        return
    if operation.request.name == AWAIT_WORK_COMPLETION:
        returned = value.get("claimed_input")
    elif operation.request.name == InteractionOperation.GET.value:
        returned = value.get("message_id")
    else:
        return
    if isinstance(returned, str):
        consume_returned_input(tx, operation, MessageId(returned))


def _require_live_caller(
    tx: ContextTransaction, request: RecordSyscallRequest, *, ended: bool
) -> None:
    """Refuse a call that neither the Host nor live code or an App makes.

    A call that has ended is recorded for the code that made it, whatever the
    instructions are by now; only one that may still act needs the current ones.
    """

    origin = request.origin
    if (
        request.context_id == tx.context.context_id
        and request.run_id is None
        and (
            isinstance(origin, HostOperationOrigin)
            or (
                isinstance(origin, AppPortOperationOrigin)
                and _app_calls(tx, request, origin)
            )
            or (
                isinstance(origin, CodeRunOperationOrigin)
                and _code_calls(tx, request, origin, ended=ended)
            )
        )
    ):
        return
    raise ContextCommandRefused(
        "A call requires the live code or App that makes it; "
        f"operation_id={request.operation_id!r} origin={origin!r}"
    )


def _app_calls(
    tx: ContextTransaction,
    request: RecordSyscallRequest,
    origin: AppPortOperationOrigin,
) -> bool:
    lineage = request.app_lineage
    return (
        request.host_handle_source_operation_id is None
        and lineage is not None
        and lineage.nodes[-1] == context_record(tx)
        and binding_for_app_origin(lineage, origin) is not None
        and app_shell_request_matches(origin, request.operation_id, request.request)
        and not any(
            isinstance(running.origin, AppPortOperationOrigin)
            and running.origin.name == origin.name
            for running in tx.where(OPERATION, *OPERATION.unfinished)
        )
    )


def _code_calls(
    tx: ContextTransaction,
    request: RecordSyscallRequest,
    origin: CodeRunOperationOrigin,
    *,
    ended: bool,
) -> bool:
    if request.host_admission is not None:
        return False
    source_id = request.host_handle_source_operation_id
    if source_id is None:
        return _claimed(tx, origin) is not None if ended else runs_now(tx, origin)
    source = tx.get(OPERATION, str(source_id))
    return (
        source is not None
        and source.context_id == request.context_id
        and source.origin == origin
        and source.phase is OperationPhase.EXECUTING
        and source.host_handle_source_operation_id is None
        and calling_code(tx, source) is not None
    )


def _require_live_source(
    tx: ContextTransaction, operation: NativeOperationRecord, *, has_handle: bool
) -> None:
    """Refuse the start of a call whose code, goal or Context has moved on."""

    if (
        isinstance(operation.origin, CodeRunOperationOrigin)
        and not (has_handle and context_of(tx).lifecycle is ContextLifecycle.OPEN)
        and calling_code(tx, operation) is None
    ):
        raise ContextCommandRefused(
            "The start of a call requires its current code; "
            f"operation_id={operation.operation_id!r}"
        )


def runs_now(rows: RowReader, origin: CodeRunOperationOrigin) -> bool:
    """Whether the code that makes this call runs and may still ask for work."""

    claim = _claimed(rows, origin)
    return (
        claim is not None
        and claim.goal_revision == goal_revision(rows)
        and not ended_by_cancel(context_of(rows), claim)
    )


def _claimed(rows: RowReader, origin: CodeRunOperationOrigin) -> CodeRunClaim | None:
    """The claim of this Context under which the code of a call still runs."""

    claim = rows.get(CODE_RUN_CLAIM, str(origin.claim_message_id))
    held = claim is not None and claim.context_id == context_of(rows).context_id
    return claim if held else None


OPERATION_COMMANDS: dict[CommandName, RowCommand[ContextTransaction]] = {
    RECORD_OPERATION: row_command(RecordOperation, record_operation),
}


__all__ = [
    "OPERATION_COMMANDS",
    "calls_left_by_code",
    "outlived_its_code",
    "record_operation",
    "runs_now",
]
