"""One CodeRun as the Dashboard states it, from its rows."""

from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.json import JsonObject
from perdura.abi.notice.agent_context import (
    AgentDataPlaneBufferOverLimitOmission,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneUnserializableOmission,
)
from perdura.abi.tool.async_result import result_state_for_operation_outcome
from perdura.abi.tool.handle_status import (
    HandleStates,
    ReferenceState,
    ResultState,
    SessionState,
    handle_state_summary,
)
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
from perdura.kernel.communication.message_rows import response_to
from perdura.kernel.communication.models import InteractionRequestContent
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    NamespaceWriter,
    code_run_public_execution_id,
)
from perdura.kernel.context.events.registration import subscription_handle_row
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CHANNEL,
    CODE_RUN_RECORD,
    MESSAGE,
    NAMESPACE_VIEW,
    OPERATION,
    SUBSCRIPTION,
    WORK_ITEM,
)
from perdura.kernel.context.work.operations import operation_work_item_id, work_change
from perdura.kernel.context.work.projection import work_item_handle_data
from perdura.kernel.delivery.send_rows import sends_of
from perdura.kernel.execution.sandbox_errors import (
    SANDBOX_DEATH_STEP_ERROR_LOCATION,
)
from perdura.kernel.execution.usage import (
    turn_calls,
    turn_duration_ms,
)
from perdura.kernel.execution.variable_memory import (
    OVERSIZED_RESIDENT_VARIABLE_BYTES,
    is_oversized_resident_variable,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId, OccurredAt

# The Agent's own Context Handle is omitted, matching render_handles_section.
_SELF_CONTEXT_PATH = "me.context"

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


def namespace_subscription_message_ids(rows: ContextRows) -> tuple[MessageId, ...]:
    """Registration messages whose timestamps give subscription Handles a `since`."""

    current = rows.get(NAMESPACE_VIEW, "singleton")
    if current is None:
        return ()
    message_ids: list[MessageId] = []
    for item in current.observed().handles:
        raw_id = item.state.identity.get("subscription_id")
        if not isinstance(raw_id, str) or not raw_id:
            continue
        subscription = rows.get(SUBSCRIPTION, raw_id)
        if subscription is not None:
            message_ids.append(subscription.registered_message_id)
    return tuple(dict.fromkeys(message_ids))


def namespace_view(
    rows: ContextRows,
    observed_at: OccurredAt,
    *,
    message_times: Mapping[MessageId, OccurredAt] = {},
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
            oversized_resident_bytes=OVERSIZED_RESIDENT_VARIABLE_BYTES,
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
        message_times=message_times,
    )


type _Writers = dict[str, tuple[DashboardCodeRunRef, str | None]]


def _writer_ref(rows: ContextRows, writer: NamespaceWriter) -> DashboardCodeRunRef:
    record = rows.get(CODE_RUN_RECORD, str(writer.code_run_id))
    return DashboardCodeRunRef(
        context_id=rows.context.context_id,
        inference_id=None if record is None else code_run_public_execution_id(record),
        code_run_id=DashboardCodeRunId(str(writer.code_run_id)),
    )


def _handle_view(
    rows: ContextRows,
    item: AgentDataPlaneHandleObservation,
    *,
    message_times: Mapping[MessageId, OccurredAt],
) -> DashboardNamespaceHandleView:
    reported = item.state.states()
    reference = reported.reference
    session = reported.session
    result = reported.result
    identity: JsonObject = dict(item.state.identity)
    details: JsonObject = dict(item.state.details)
    operation_outcome = None if item.operation is None else item.operation.outcome
    since: OccurredAt | None = None
    channel_closed = False

    if isinstance(raw_op := identity.get("operation_id"), str) and raw_op:
        operation = rows.get(OPERATION, raw_op)
        if operation is None:
            reference = ReferenceState.GONE
        else:
            reference = ReferenceState.PRESENT
            operation_outcome = operation.outcome
            result = result_state_for_operation_outcome(operation.outcome)
            since = operation.requested_at
    elif isinstance(raw_work := identity.get("work_item_id"), str) and raw_work:
        work_item = rows.get(WORK_ITEM, raw_work)
        if work_item is None:
            reference = ReferenceState.GONE
        else:
            reference = ReferenceState.PRESENT
            details = work_item_handle_data(rows, work_item)
            since = work_item.clock.created_at
    elif isinstance(raw_sub := identity.get("subscription_id"), str) and raw_sub:
        subscription = rows.get(SUBSCRIPTION, raw_sub)
        if subscription is None:
            reference = ReferenceState.GONE
        else:
            reference = ReferenceState.PRESENT
            details = subscription_handle_row(subscription)
            since = message_times.get(subscription.registered_message_id)
    elif isinstance(raw_msg := identity.get("message_id"), str) and raw_msg:
        message = rows.get(MESSAGE, raw_msg)
        if message is None:
            reference = ReferenceState.GONE
        else:
            reference = ReferenceState.PRESENT
            since = message.occurred_at
            if isinstance(message.content, InteractionRequestContent):
                ended = response_to(rows, message.message_id) is not None or any(
                    send.settled and not send.delivered
                    for send in sends_of(rows, message.message_id)
                )
                result = ResultState.COMPLETED if ended else ResultState.PENDING
    elif isinstance(raw_chan := identity.get("channel_id"), str) and raw_chan:
        channel = rows.get(CHANNEL, raw_chan)
        if channel is None:
            reference = ReferenceState.GONE
        else:
            reference = ReferenceState.PRESENT
            since = channel.created_at
            channel_closed = not channel.is_open
            if "name" not in details:
                details["name"] = str(channel.definition.name)

    resolved = HandleStates(reference=reference, session=session, result=result)
    is_open = (
        resolved.reference is ReferenceState.PRESENT
        and resolved.session not in {SessionState.CLOSED, SessionState.CRASHED}
        and resolved.result not in {ResultState.COMPLETED, ResultState.CANCELLED}
        and not channel_closed
        and details.get("phase") not in {"completed", "cancelled"}
        and details.get("status") not in {"cancelled", "exhausted"}
    )
    return DashboardNamespaceHandleView(
        name=item.public_path,
        type_label=item.handle_type,
        lifecycle=item.lifecycle_kind.value,
        states=handle_state_summary(item.state.kind, resolved),
        reference=resolved.reference,
        session=resolved.session,
        result=resolved.result,
        identity=identity,
        details=details,
        operation_outcome=operation_outcome,
        since=since,
        open=is_open,
    )


def _namespace(
    rows: ContextRows,
    observation: AgentDataPlaneNamespaceObservation,
    *,
    observed_at: OccurredAt,
    left_by: DashboardCodeRunRef | None,
    writers: _Writers,
    message_times: Mapping[MessageId, OccurredAt],
) -> DashboardNamespaceView:
    def writer(identity: str | None) -> tuple[DashboardCodeRunRef | None, str | None]:
        return (None, None) if identity is None else writers.get(identity, (None, None))

    variables = []
    for item in observation.variables:
        ref, title = writer(item.last_changed_step_id)
        omission = item.checkpoint_omission
        variables.append(
            DashboardNamespaceVariableView(
                name=item.public_path,
                type_label=item.value_type,
                excerpt=item.bounded_value_excerpt,
                estimated_bytes=item.estimated_bytes,
                oversized=is_oversized_resident_variable(item.estimated_bytes),
                saved=omission is None,
                unsaved_kind=None if omission is None else omission.kind,
                unsaved_detail=(
                    omission.error
                    if isinstance(omission, AgentDataPlaneUnserializableOmission)
                    else None
                ),
                unsaved_buffer_bytes=(
                    omission.buffer_bytes
                    if isinstance(omission, AgentDataPlaneBufferOverLimitOmission)
                    else None
                ),
                unsaved_limit_bytes=(
                    omission.limit_bytes
                    if isinstance(omission, AgentDataPlaneBufferOverLimitOmission)
                    else None
                ),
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
            _handle_view(rows, item, message_times=message_times)
            for item in observation.handles
            if item.public_path != _SELF_CONTEXT_PATH
        ),
        total_bytes=observation.variable_memory_total_bytes,
        oversized_resident_bytes=OVERSIZED_RESIDENT_VARIABLE_BYTES,
    )


__all__ = [
    "code_run_error",
    "code_run_view",
    "namespace_subscription_message_ids",
    "namespace_view",
    "stated_operations",
    "usage_view",
    "work_transitions",
]
