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
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.events import EventSourceKind
from perdura.abi.plugin.interaction_protocol import INTERACTION_REQUEST_HANDLE_TYPES
from perdura.abi.tool.handle_status import (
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
    DashboardCodeRunNamespaceChangeCountsView,
    DashboardCodeRunOrigin,
    DashboardCodeRunRef,
    DashboardCodeRunStatus,
    DashboardCodeRunView,
    DashboardCodeRunWakeKind,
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
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CHANNEL,
    CODE_RUN_RECORD,
    INPUT,
    MESSAGE,
    NAMESPACE_VIEW,
    OPERATION,
    SUBSCRIPTION,
    WORK_ITEM,
    addressed_inference,
)
from perdura.kernel.context.work.operations import operation_work_item_id, work_change
from perdura.kernel.execution.handle_authorities import (
    CHANNEL_HANDLE_TYPES,
    COMMUNICATION_MESSAGE_HANDLE_TYPE,
    EVENT_SUBSCRIPTION_HANDLE_TYPE,
    OPERATION_HANDLE_TYPES,
    WORK_ITEM_HANDLE_TYPE,
)
from perdura.kernel.execution.handle_state_refresh import (
    observe_handle_from_rows,
    resolve_handle_states,
)
from perdura.kernel.execution.observation_deltas import code_head_call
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
_MESSAGE_HANDLE_TYPES = frozenset(
    {COMMUNICATION_MESSAGE_HANDLE_TYPE, *INTERACTION_REQUEST_HANDLE_TYPES.values()}
)

_TRANSITIONS = {
    WorkOperation.CREATE: DashboardWorkTransitionKind.CREATED,
    WorkOperation.START: DashboardWorkTransitionKind.STARTED,
    WorkOperation.UPDATE: DashboardWorkTransitionKind.REVISED,
    WorkOperation.COMPLETE: DashboardWorkTransitionKind.COMPLETED,
    WorkOperation.CANCEL: DashboardWorkTransitionKind.CANCELLED,
}


def _code_run_head_call(rows: RowReader, fact: CodeRunFact) -> str | None:
    if fact.head_call is not None:
        return fact.head_call
    archived = archived_code_run(rows, str(fact.code_run_id))
    if archived is not None and archived.code is not None:
        return code_head_call(archived.code)
    return None


def _code_run_wake_kind(rows: RowReader, fact: CodeRunFact) -> DashboardCodeRunWakeKind:
    if fact.origin is DashboardCodeRunOrigin.MAINTENANCE:
        return DashboardCodeRunWakeKind.MAINTENANCE
    if fact.origin is DashboardCodeRunOrigin.SUBSCRIPTION:
        subscription = (
            None
            if fact.subscription_id is None
            else rows.get(SUBSCRIPTION, str(fact.subscription_id))
        )
        if (
            subscription is not None
            and subscription.subscription.source.kind is EventSourceKind.MESSAGE
        ):
            return DashboardCodeRunWakeKind.MESSAGE
        return DashboardCodeRunWakeKind.SUBSCRIPTION
    admission = (
        None
        if fact.inference_id is None
        else addressed_inference(rows, fact.inference_id)
    )
    if admission is None:
        return DashboardCodeRunWakeKind.CODE
    if admission.maintenance:
        return DashboardCodeRunWakeKind.MAINTENANCE
    wake_id = str(admission.origin.input_message_id)
    if (
        admission.communication_origin is not None
        or rows.get(MESSAGE, wake_id) is not None
    ):
        return DashboardCodeRunWakeKind.MESSAGE
    entry = rows.get(INPUT, wake_id)
    if entry is not None:
        if entry.name == EVENT_FIRED:
            return DashboardCodeRunWakeKind.SUBSCRIPTION
        if entry.name == MESSAGE_POSTED:
            return DashboardCodeRunWakeKind.MESSAGE
    return DashboardCodeRunWakeKind.CODE


def code_run_view(rows: RowReader, fact: CodeRunFact) -> DashboardCodeRunView:
    turn = fact.turn
    counts = fact.namespace_change_counts
    return DashboardCodeRunView(
        context_id=fact.context_id,
        code_run_id=fact.code_run_id,
        number=fact.number,
        inference_id=fact.inference_id,
        subscription_id=fact.subscription_id,
        origin=fact.origin,
        wake_kind=_code_run_wake_kind(rows, fact),
        title=fact.title,
        head_call=_code_run_head_call(rows, fact),
        status=fact.status,
        submitted_at=fact.submitted_at,
        started_at=fact.started_at,
        settled_at=fact.settled_at,
        usage=None if turn is None else usage_view(turn_calls(turn)),
        inference_ms=None if turn is None else turn_duration_ms(turn),
        execution_ms=fact.execution_ms,
        operations=stated_operations(rows, fact),
        work_item_transitions=work_transitions(rows, fact),
        namespace_change_counts=None
        if counts is None
        else DashboardCodeRunNamespaceChangeCountsView(
            variables=counts.variables,
            functions=counts.functions,
            handles=counts.handles,
        ),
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
    if fact.status is DashboardCodeRunStatus.UNREADABLE:
        return DashboardCodeRunErrorView(summary=fact.error or fact.status.value)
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
        if item.handle_type != EVENT_SUBSCRIPTION_HANDLE_TYPE:
            continue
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
    message_times: Mapping[MessageId, OccurredAt],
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


def _handle_since(
    rows: ContextRows,
    item: AgentDataPlaneHandleObservation,
    *,
    has_operation_answer: bool,
    message_times: Mapping[MessageId, OccurredAt],
) -> OccurredAt | None:
    identity = item.state.identity
    if has_operation_answer or item.handle_type in OPERATION_HANDLE_TYPES:
        raw_op = identity.get("operation_id")
        if isinstance(raw_op, str) and raw_op:
            operation = rows.get(OPERATION, raw_op)
            return None if operation is None else operation.requested_at
        return None
    if item.handle_type == WORK_ITEM_HANDLE_TYPE:
        raw_work = identity.get("work_item_id")
        if isinstance(raw_work, str) and raw_work:
            work_item = rows.get(WORK_ITEM, raw_work)
            return None if work_item is None else work_item.clock.created_at
        return None
    if item.handle_type == EVENT_SUBSCRIPTION_HANDLE_TYPE:
        raw_sub = identity.get("subscription_id")
        if isinstance(raw_sub, str) and raw_sub:
            subscription = rows.get(SUBSCRIPTION, raw_sub)
            return (
                None
                if subscription is None
                else message_times.get(subscription.registered_message_id)
            )
        return None
    if item.handle_type in _MESSAGE_HANDLE_TYPES:
        raw_msg = identity.get("message_id")
        if isinstance(raw_msg, str) and raw_msg:
            message = rows.get(MESSAGE, raw_msg)
            return None if message is None else message.occurred_at
        return None
    if item.handle_type in CHANNEL_HANDLE_TYPES:
        raw_chan = identity.get("channel_id")
        if isinstance(raw_chan, str) and raw_chan:
            channel = rows.get(CHANNEL, raw_chan)
            return None if channel is None else channel.created_at
        return None
    return None


def _handle_view(
    rows: ContextRows,
    item: AgentDataPlaneHandleObservation,
    *,
    observed_at: OccurredAt,
    message_times: Mapping[MessageId, OccurredAt],
) -> DashboardNamespaceHandleView:
    reported = item.state.states()
    identity: JsonObject = dict(item.state.identity)
    answer = observe_handle_from_rows(rows, item, observed_at=observed_at)
    resolved = (
        reported if answer is None else resolve_handle_states(reported, answer.states)
    )
    details: JsonObject = (
        dict(item.state.details)
        if answer is None or answer.details is None
        else dict(answer.details)
    )
    operation_outcome = (
        (None if item.operation is None else item.operation.outcome)
        if answer is None or answer.operation is None
        else answer.operation.outcome
    )
    since = _handle_since(
        rows,
        item,
        has_operation_answer=answer is not None and answer.operation is not None,
        message_times=message_times,
    )
    channel_closed = (
        item.handle_type in CHANNEL_HANDLE_TYPES and details.get("open") is False
    )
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
            _handle_view(
                rows,
                item,
                observed_at=observed_at,
                message_times=message_times,
            )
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
