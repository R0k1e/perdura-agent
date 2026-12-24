"""What an Agent did in a CodeRun a released build ran as a Step.

The upgrade of a released store keeps each Step's CodeRun record and
settlement in current state and its code, output, calls and reply in the
archive, which only a read of history holds. These views read the archive
where a native CodeRun reads its submission and its model request.
"""

from __future__ import annotations

import json

from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationRecord,
)
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.operation_views import operation_view, payload_excerpt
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
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.observation_render import executed_line_count
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import MessageId, OccurredAt

_ARCHIVE: DerivedIndex[ContextState, dict[str, ArchivedCodeRun]] = DerivedIndex()


def archived_code_run(state: ContextState, code_run_id: str) -> ArchivedCodeRun | None:
    """The archive of one CodeRun, None for one the native runtime ran.

    It reads history: a current state without it refuses.
    """

    archive = state.archived_code_runs
    if not archive:
        return None
    return _ARCHIVE.of(state, lambda: {item.code_run_id: item for item in archive}).get(
        code_run_id
    )


def archived_operations(
    state: ContextState, archived: ArchivedCodeRun, fact: CodeRunFact
) -> tuple[DashboardOperationView, ...]:
    """Its calls, then the Operations no recorded call raised.

    A call whose Operation settled after the CodeRun ended states how that
    Operation settled.
    """

    operations = (
        () if fact.claim_id is None else state.operations.of_code_run(fact.claim_id)
    )
    recorded = frozenset(call.key for call in archived.tool_calls)
    committed: dict[str, list[MessageId]] = {}
    settled_later: dict[str, OperationRecord] = {}
    unattributed: list[OperationRecord] = []
    for operation in operations:
        key = operation.request.invocation_key
        if key is None or key not in recorded:
            unattributed.append(operation)
            continue
        if operation.result is not None:
            committed.setdefault(key, []).extend(operation.result.committed_message_ids)
        if (
            operation.request.tool_name is not None
            and fact.settled_at is not None
            and (
                operation.terminal_at is None or operation.terminal_at > fact.settled_at
            )
        ):
            settled_later[key] = operation
    return (
        *(
            _call_view(
                call,
                (*call.committed_message_ids, *committed.get(call.key, ())),
                settled_later.get(call.key),
            )
            for call in archived.tool_calls
        ),
        *map(operation_view, unattributed),
    )


def _call_view(
    call: ArchivedToolCall,
    committed: tuple[MessageId, ...],
    settled_later: OperationRecord | None,
) -> DashboardOperationView:
    if settled_later is not None:
        return operation_view(settled_later).model_copy(
            update={
                "operation_id": call.key,
                "parent_operation_id": call.parent_key,
                "args_excerpt": payload_excerpt(call.arguments),
                "source_line": call.source_line,
            }
        )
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


def archived_reply(state: ContextState, code_run_id: str | None) -> str | None:
    """What the model answered with a CodeRun's code, when it is archived."""

    if code_run_id is None:
        return None
    archived = archived_code_run(state, code_run_id)
    return None if archived is None or not archived.reply else archived.reply.strip()


__all__ = [
    "archived_code_run",
    "archived_detail",
    "archived_error",
    "archived_operations",
    "archived_reply",
    "archived_text",
]
