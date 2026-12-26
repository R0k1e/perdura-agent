"""Whether the code behind an open call may still ask a person, read from rows."""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.execution.syscall import CodeRunOperationOrigin, OperationPhase
from perdura.kernel.context.commands import ContextCommandRefused
from perdura.kernel.context.operation_source import (
    CodeRunCancelled,
    DetachedCallCannotAsk,
    NonInteractiveCallCannotAsk,
)
from perdura.kernel.context.rows import (
    CODE_RUN,
    CODE_RUN_CLAIM,
    CODE_RUN_RECORD,
    INFERENCE,
    context_of,
)
from perdura.kernel.inbox.claims import calling_code, goal_revision
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord

_UNAVAILABLE = (
    "Permission request operation is stopped or belongs to an unavailable goal"
)


def require_live_call(
    rows: RowReader,
    operation: NativeOperationRecord | None,
    *,
    goal_epoch: int,
    require_interactive: bool = True,
) -> None:
    """Refuse a call that ended, was stopped, or has nobody left who asks.

    A call can ask in the goal it was made in only. One that outlives its code
    goes on, but nobody waits for it to ask, so it asks for no new decision.
    """

    context = context_of(rows)
    if (
        context.lifecycle is not ContextLifecycle.OPEN
        or context.opened_message_id is None
        or operation is None
        or operation.context_id != context.context_id
        or operation.run_id is not None
        or operation.phase
        not in {OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING}
        or not isinstance(origin := operation.origin, CodeRunOperationOrigin)
    ):
        raise ContextCommandRefused(
            "Permission request has no exact live originating operation"
        )
    if context.permission_goal_epoch != goal_epoch or context.paused:
        raise ContextCommandRefused(_UNAVAILABLE)
    claim = rows.get(CODE_RUN_CLAIM, str(origin.claim_message_id))
    submission = None if claim is None else rows.get(CODE_RUN, str(claim.code_run_id))
    # The work of a Handle goes on after the code that started it ended.
    works_on = operation.returned_handle or (
        operation.host_handle_source_operation_id is not None
        and operation.phase is OperationPhase.EXECUTING
    )
    if claim is None or submission is None:
        if works_on:
            return
        if calling_code(rows, operation) is None:
            raise ContextCommandRefused("The code that made this call has ended")
        if require_interactive:
            raise DetachedCallCannotAsk("The code that made this call has ended")
        return
    record = rows.get(CODE_RUN_RECORD, str(claim.code_run_id))
    if record is not None and record.cancel_reason is not None:
        if works_on:
            return
        raise CodeRunCancelled("The code that made this call was cancelled")
    request = submission.inference_origin
    if require_interactive and request is not None:
        admission = rows.sound_row(INFERENCE, str(request.operation_id))
        if (
            admission is not None
            and admission.interaction_mode is RunInteractionMode.NON_INTERACTIVE
        ):
            raise NonInteractiveCallCannotAsk(_UNAVAILABLE)
        if admission is None or admission.interaction_mode is None:
            raise ContextCommandRefused(_UNAVAILABLE)
    if claim.context_id != context.context_id or claim.goal_revision != goal_revision(
        rows
    ):
        raise ContextCommandRefused(_UNAVAILABLE)


__all__ = ["require_live_call"]
