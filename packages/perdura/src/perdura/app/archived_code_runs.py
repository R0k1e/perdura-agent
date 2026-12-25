"""What an Agent did in a CodeRun a released build ran as a Step.

The upgrade of a released store keeps each Step's CodeRun record and
settlement as rows and its code, output, calls and reply in an archive row of
its own. These views read the archive where a native CodeRun reads its
submission and its model request.
"""

from __future__ import annotations

import json

from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
)
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_facts import code_run_operations
from perdura.app.operation_views import (
    is_internal_operation_name,
    operation_view,
    payload_excerpt,
)
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunDetailView,
    DashboardCodeRunErrorView,
    DashboardCodeRunView,
    DashboardOperationView,
    DashboardTextOutputView,
)
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.kernel.context.archived_code_run import (
    ArchivedCodeRun,
    ArchivedCodeRunError,
    ArchivedToolCall,
)
from perdura.kernel.context.rows import CODE_RUN_ARCHIVE
from perdura.kernel.execution.observation_render import executed_line_count
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import MessageId, OccurredAt

# Retired v0.1.4 Step suspension syscall; it paused execution rather than
# running an Agent tool call.
RETIRED_ARCHIVED_CONTROL_SYSCALLS = frozenset({"run.suspend"})


def archived_code_run(rows: RowReader, code_run_id: str) -> ArchivedCodeRun | None:
    """The archive of one CodeRun, None for one the native runtime ran."""

    return rows.get(CODE_RUN_ARCHIVE, code_run_id)


def is_archived_tool_operation(operation: NativeOperationRecord) -> bool:
    """Whether an Operation on a released CodeRun is an Agent tool call."""

    return (
        operation.request.tool_name is not None
        and operation.request.name not in RETIRED_ARCHIVED_CONTROL_SYSCALLS
    )


def archived_operations(
    rows: RowReader, archived: ArchivedCodeRun, fact: CodeRunFact
) -> tuple[DashboardOperationView, ...]:
    """Its recorded calls, then any unrecorded tool calls from an interrupted Step."""

    recorded = frozenset(call.key for call in archived.tool_calls)
    committed: dict[str, list[MessageId]] = {}
    unattributed: list[NativeOperationRecord] = []
    for operation in code_run_operations(rows, fact):
        key = operation.request.invocation_key
        if key is not None and key in recorded:
            if operation.result is not None:
                committed.setdefault(key, []).extend(
                    operation.result.committed_message_ids
                )
            continue
        if is_archived_tool_operation(operation):
            unattributed.append(operation)
    raised = {
        operation.request.invocation_key
        for operation in unattributed
        if operation.request.name != TOOL_OUTCOME_SYSCALL
    }
    return (
        *(
            _call_view(
                call,
                (*call.committed_message_ids, *committed.get(call.key, ())),
            )
            for call in archived.tool_calls
        ),
        *(
            operation_view(operation)
            for operation in unattributed
            if operation.request.name != TOOL_OUTCOME_SYSCALL
            or operation.request.invocation_key not in raised
        ),
    )


def _call_view(
    call: ArchivedToolCall,
    committed: tuple[MessageId, ...],
) -> DashboardOperationView:
    return DashboardOperationView(
        operation_id=call.key,
        parent_operation_id=call.parent_key,
        name=call.name,
        outcome=OperationOutcome.SUCCEEDED
        if call.error is None
        else OperationOutcome.FAILED,
        certainty=OperationOutcomeCertainty.TERMINAL_RESULT,
        args_excerpt=payload_excerpt(call.arguments),
        result_excerpt=payload_excerpt(call.result),
        error_summary=call.error,
        source_line=call.source_line,
        duration_ms=call.duration_ms,
        external_effect=not is_internal_operation_name(call.name),
        committed_message_ids=committed,
    )


def archived_error(
    error: ArchivedCodeRunError | None,
) -> DashboardCodeRunErrorView | None:
    if error is None:
        return None
    return DashboardCodeRunErrorView(
        summary=error.summary,
        category=error.category,
        location=error.location,
        executed_line_count=None
        if error.location is None
        else executed_line_count(failure_location=error.location),
        failure_code=error.failure_code,
    )


def archived_detail(
    archived: ArchivedCodeRun,
    view: DashboardCodeRunView,
    *,
    cursor: MessageLogCursor,
    observed_at: OccurredAt,
) -> DashboardCodeRunDetailView:
    return DashboardCodeRunDetailView(
        code_run=view,
        cursor=cursor,
        observed_at=observed_at,
        code=archived.code,
        stdout=None
        if not archived.stdout
        else DashboardTextOutputView(
            text=archived.stdout, omitted_characters=archived.stdout_omitted
        ),
        error=archived_error(archived.error),
        finish_reason=archived.finish_reason,
    )


def archived_text(archived: ArchivedCodeRun) -> str:
    """What the CodeRun printed and its calls returned, as one searchable text."""

    parts = [archived.stdout] if archived.stdout else []
    parts.extend(
        json.dumps(call.result, ensure_ascii=False, sort_keys=True)
        for call in archived.tool_calls
        if call.result is not None
    )
    if archived.error is not None:
        parts.append(archived.error.summary)
    return "\n".join(parts)


__all__ = [
    "RETIRED_ARCHIVED_CONTROL_SYSCALLS",
    "archived_code_run",
    "archived_detail",
    "archived_error",
    "archived_operations",
    "archived_text",
    "is_archived_tool_operation",
]
