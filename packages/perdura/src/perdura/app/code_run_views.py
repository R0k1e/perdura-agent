"""One CodeRun as the Dashboard states it, from its rows."""

from __future__ import annotations

from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.app.archived_code_runs import archived_code_run, archived_operations
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_facts import code_run_operations
from perdura.app.operation_views import operation_view
from perdura.app.turn_usage_view import usage_view
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunErrorView,
    DashboardCodeRunId,
    DashboardCodeRunRef,
    DashboardCodeRunStatus,
    DashboardCodeRunView,
    DashboardNamespaceFunctionView,
    DashboardNamespaceHandleView,
    DashboardNamespaceVariableView,
    DashboardNamespaceView,
    DashboardOperationView,
    DashboardWorkItemTransitionView,
    DashboardWorkTransitionKind,
)
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    NamespaceWriter,
    code_run_public_execution_id,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CODE_RUN_RECORD, NAMESPACE_VIEW
from perdura.kernel.context.work.operations import operation_work_item_id, work_change
from perdura.kernel.execution.sandbox_errors import (
    SANDBOX_DEATH_STEP_ERROR_LOCATION,
)
from perdura.kernel.execution.usage import (
    turn_calls,
    turn_duration_ms,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import OccurredAt

_TRANSITIONS = {
    WorkOperation.CREATE: DashboardWorkTransitionKind.CREATED,
    WorkOperation.START: DashboardWorkTransitionKind.STARTED,
    WorkOperation.UPDATE: DashboardWorkTransitionKind.REVISED,
    WorkOperation.COMPLETE: DashboardWorkTransitionKind.COMPLETED,
    WorkOperation.CANCEL: DashboardWorkTransitionKind.CANCELLED,
}


def code_run_view(rows: RowReader, fact: CodeRunFact) -> DashboardCodeRunView:
    turn = fact.turn
    return DashboardCodeRunView(
        context_id=fact.context_id,
        code_run_id=fact.code_run_id,
        number=fact.number,
        inference_id=fact.inference_id,
        subscription_id=fact.subscription_id,
        origin=fact.origin,
        title=fact.title,
        status=fact.status,
        submitted_at=fact.submitted_at,
        started_at=fact.started_at,
        settled_at=fact.settled_at,
        usage=None if turn is None else usage_view(turn_calls(turn)),
        inference_ms=None if turn is None else turn_duration_ms(turn),
        execution_ms=fact.execution_ms,
        operations=stated_operations(rows, fact),
        work_item_transitions=work_transitions(rows, fact),
        error=fact.error,
    )


def stated_operations(
    rows: RowReader, fact: CodeRunFact
) -> tuple[DashboardOperationView, ...]:
    """The Operations one CodeRun committed, each stated once, in order.

    A Tool call that raised its own Operations also records its outcome; that
    record is shown only for a call nothing else in the ledger shows.
    """

    archived = archived_code_run(rows, str(fact.code_run_id))
    if archived is not None:
        return archived_operations(rows, archived, fact)
    operations = code_run_operations(rows, fact)
    raised = {
        operation.request.invocation_key
        for operation in operations
        if operation.request.name != TOOL_OUTCOME_SYSCALL
    }
    return tuple(
        operation_view(operation)
        for operation in operations
        if operation.request.name != TOOL_OUTCOME_SYSCALL
        or operation.request.invocation_key not in raised
    )


def work_transitions(
    rows: RowReader, fact: CodeRunFact
) -> tuple[DashboardWorkItemTransitionView, ...]:
    return tuple(
        DashboardWorkItemTransitionView(
            work_item_id=work_item_id, transition=_TRANSITIONS[change]
        )
        for operation in code_run_operations(rows, fact)
        if (change := work_change(operation)) is not None
        and (work_item_id := operation_work_item_id(operation)) is not None
    )


def code_run_error(fact: CodeRunFact) -> DashboardCodeRunErrorView | None:
    settlement = fact.settlement
    if settlement is None or fact.status in {
        DashboardCodeRunStatus.SUCCEEDED,
        DashboardCodeRunStatus.NEEDS_DECISION,
    }:
        return None
    return DashboardCodeRunErrorView(
        summary=fact.error or fact.status.value,
        exception_type=settlement.exception_type,
        # Only an interrupted CodeRun whose sandbox died records a type.
        location=SANDBOX_DEATH_STEP_ERROR_LOCATION
        if settlement.outcome is CodeRunOutcome.INTERRUPTED
        and settlement.exception_type is not None
        and not settlement.stopped_by_host
        else None,
        traceback=settlement.traceback,
    )


def namespace_view(
    rows: ContextRows, observed_at: OccurredAt
) -> DashboardNamespaceView:
    """The variables the latest CodeRun that committed its namespace left."""

    current = rows.get(NAMESPACE_VIEW, "singleton")
    context_id = rows.context.context_id
    if current is None:
        return DashboardNamespaceView(
            context_id=context_id,
            cursor=encode_message_log_cursor(rows.position),
            observed_at=observed_at,
            left_by=None,
        )
    record = next(
        iter(rows.where(CODE_RUN_RECORD, "claim", str(current.claim_id))), None
    )
    return _namespace(
        rows,
        current.observed(),
        observed_at=observed_at,
        left_by=None
        if record is None
        else DashboardCodeRunRef(
            context_id=context_id,
            inference_id=code_run_public_execution_id(record),
            code_run_id=DashboardCodeRunId(str(record.code_run_id)),
        ),
        writers={
            str(writer.claim_id): (_writer_ref(rows, writer), writer.title)
            for writer in current.writers
        },
    )


type _Writers = dict[str, tuple[DashboardCodeRunRef, str | None]]


def _writer_ref(rows: ContextRows, writer: NamespaceWriter) -> DashboardCodeRunRef:
    record = rows.get(CODE_RUN_RECORD, str(writer.code_run_id))
    return DashboardCodeRunRef(
        context_id=rows.context.context_id,
        inference_id=None if record is None else code_run_public_execution_id(record),
        code_run_id=DashboardCodeRunId(str(writer.code_run_id)),
    )


def _namespace(
    rows: ContextRows,
    observation: AgentDataPlaneNamespaceObservation,
    *,
    observed_at: OccurredAt,
    left_by: DashboardCodeRunRef | None,
    writers: _Writers,
) -> DashboardNamespaceView:
    def writer(identity: str | None) -> tuple[DashboardCodeRunRef | None, str | None]:
        return (None, None) if identity is None else writers.get(identity, (None, None))

    variables = []
    for item in observation.variables:
        ref, title = writer(item.last_changed_step_id)
        variables.append(
            DashboardNamespaceVariableView(
                name=item.public_path,
                type_label=item.value_type,
                excerpt=item.bounded_value_excerpt,
                estimated_bytes=item.estimated_bytes,
                written_by=ref,
                written_by_title=title,
            )
        )
    functions = []
    for item in observation.functions:
        ref, title = writer(item.last_modified_step_id)
        functions.append(
            DashboardNamespaceFunctionView(
                name=item.public_path,
                signature=item.signature,
                documentation=item.documentation_summary,
                written_by=ref,
                written_by_title=title,
            )
        )
    return DashboardNamespaceView(
        context_id=rows.context.context_id,
        cursor=encode_message_log_cursor(rows.position),
        observed_at=observed_at,
        left_by=left_by,
        variables=tuple(variables),
        functions=tuple(functions),
        handles=tuple(
            DashboardNamespaceHandleView(
                name=item.public_path,
                type_label=item.handle_type,
                lifecycle=item.lifecycle_kind.value,
                states=item.state.summary,
            )
            for item in observation.handles
        ),
        total_bytes=observation.variable_memory_total_bytes,
    )


__all__ = [
    "code_run_error",
    "code_run_view",
    "namespace_view",
    "stated_operations",
    "usage_view",
    "work_transitions",
]
