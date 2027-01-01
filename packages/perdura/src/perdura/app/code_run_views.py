"""One CodeRun as the Dashboard states it, from its rows."""

from __future__ import annotations

from collections import defaultdict

from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.json import JsonObject
from perdura.abi.notice.data_plane_observation import (
    AgentDataPlaneBufferOverLimitOmission,
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneUnserializableOmission,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.events import EventSourceKind
from perdura.abi.plugin.interaction_intent import INTERACTION_REQUEST_HANDLE_TYPES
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
    DashboardHandleChange,
    DashboardNamespaceChanges,
    DashboardNamespaceDeltaKind,
    DashboardNamespaceFunctionView,
    DashboardNamespaceHandleView,
    DashboardNamespaceVariableView,
    DashboardNamespaceView,
    DashboardOperationRecordView,
    DashboardOperationView,
    DashboardRemovedVariable,
    DashboardVariableChange,
    DashboardWorkItemTransitionView,
    DashboardWorkTransitionKind,
)
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.kernel.context.code_run_state import (
    CodeRunOutcome,
    CodeRunRecord,
    NamespaceWriter,
    VariableLifetime,
    code_run_public_execution_id,
)
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.events.subscription_reads import sound_subscription
from perdura.kernel.context.inference_parts import first_part
from perdura.kernel.context.namespace_rows import (
    NamespaceSnapshot,
    NamespaceWindow,
    namespace_window,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    CHANNEL,
    CODE_RUN_RECORD,
    MESSAGE,
    NAMESPACE_VIEW,
    OPERATION,
    WORK_ITEM,
    latest,
    shown_inference,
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
from perdura.kernel.execution.observation_deltas import (
    code_head_call,
    handle_deltas_between,
    variable_deltas_between,
)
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
from perdura.kernel.inbox.claims import sound_input
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId, MessageId, OccurredAt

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
            else sound_subscription(rows, fact.subscription_id)
        )
        if (
            subscription is not None
            and subscription.subscription.source.kind is EventSourceKind.MESSAGE
        ):
            return DashboardCodeRunWakeKind.MESSAGE
        return DashboardCodeRunWakeKind.SUBSCRIPTION
    admission = (
        None if fact.inference_id is None else shown_inference(rows, fact.inference_id)
    )
    if admission is None:
        return DashboardCodeRunWakeKind.CODE
    if admission.maintenance:
        return DashboardCodeRunWakeKind.MAINTENANCE
    wake_id = str(first_part(rows, admission.origin).input_message_id)
    if (
        admission.communication_origin is not None
        or rows.get(MESSAGE, wake_id) is not None
    ):
        return DashboardCodeRunWakeKind.MESSAGE
    entry = sound_input(rows, MessageId(wake_id))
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
    """One entry per call. Its effects retain their own arguments and outcomes."""

    archived = archived_code_run(rows, str(fact.code_run_id))
    if archived is not None:
        return archived_operations(rows, archived, fact)
    operations = code_run_operations(rows, fact)
    calls = {
        operation.request.invocation_key: str(operation.operation_id)
        for operation in operations
        if operation.request.name == TOOL_OUTCOME_SYSCALL
        and operation.request.invocation_key is not None
    }
    effects: dict[str, list[DashboardOperationRecordView]] = defaultdict(list)
    entries: list[DashboardOperationView] = []
    for operation in operations:
        request = operation.request
        if request.name == TOOL_OUTCOME_SYSCALL:
            entries.append(
                operation_view(
                    operation,
                    parent_operation_id=calls.get(request.parent_invocation_key),
                )
            )
        elif (parent := calls.get(request.invocation_key)) is not None:
            effects[parent].append(
                operation_view(operation, parent_operation_id=parent)
            )
        else:
            entries.append(operation_view(operation))
    for index, entry in enumerate(entries):
        if raised := effects.get(entry.operation_id):
            entries[index] = entry.model_copy(
                update={
                    "effects": tuple(raised),
                    "external_effect": any(effect.external_effect for effect in raised),
                    "committed_message_ids": tuple(
                        message
                        for effect in raised
                        for message in effect.committed_message_ids
                    ),
                }
            )
    return tuple(entries)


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


def _recorded_window(
    rows: ContextRows, code_run_id: str, settled: MessageId, *, released_step: bool
) -> NamespaceWindow | None:
    if released_step:
        archive = archived_code_run(rows, code_run_id)
        return None if archive is None else rows.facts.step_namespace(archive, settled)
    return namespace_window(rows.facts.namespace_changes(settled))


def namespace_changes(
    rows: ContextRows, fact: CodeRunFact
) -> DashboardNamespaceChanges | None:
    if fact.claim_id is None or (
        not fact.released_step and fact.namespace_change_counts is None
    ):
        return None
    if fact.settled_message_id is None:
        return None
    window = _recorded_window(
        rows,
        str(fact.code_run_id),
        fact.settled_message_id,
        released_step=fact.released_step,
    )
    if window is None:
        return None
    current = window.current.observation
    previous = window.previous
    variables = variable_deltas_between(current, previous)
    handles = handle_deltas_between(current, previous)
    limit = 100
    return DashboardNamespaceChanges(
        variables=tuple(
            DashboardVariableChange(
                name=item.public_path,
                kind=DashboardNamespaceDeltaKind(item.kind.value),
                type_label=item.type_label,
                previous=item.previous_excerpt,
                current=item.current_excerpt,
            )
            for item in variables[:limit]
        ),
        handles=tuple(
            DashboardHandleChange(
                name=item.public_path,
                kind=DashboardNamespaceDeltaKind(item.kind.value),
                type_label=item.type_label,
                previous=None
                if item.previous is None
                else item.previous.state.model_dump(mode="json"),
                current=None
                if item.current is None
                else item.current.state.model_dump(mode="json"),
            )
            for item in handles[:limit]
        ),
        omitted=max(0, len(variables) - limit) + max(0, len(handles) - limit),
    )


def namespace_view(
    rows: ContextRows,
    observed_at: OccurredAt,
    code_run_id: str | None = None,
) -> DashboardNamespaceView:
    """The selected settlement or the live namespace of the Context."""

    if code_run_id is None:
        live = latest(rows, NAMESPACE_VIEW)
        current = (
            None
            if live is None
            else NamespaceSnapshot(
                live.claim_id, live.observed(), live.lifetimes, live.writers
            )
        )
    else:
        record = rows.get(CODE_RUN_RECORD, code_run_id)
        if record is None or record.claim_id is None:
            raise LookupError("This CodeRun has no recorded namespace")
        if record.settled_message_id is None:
            raise LookupError("This CodeRun has no recorded namespace")
        window = _recorded_window(
            rows,
            code_run_id,
            record.settled_message_id,
            released_step=record.run_id is not None,
        )
        if window is None and record.run_id is None:
            raise LookupError("This CodeRun has no recorded namespace")
        current = None if window is None else window.current
    context_id = rows.context.context_id
    if current is None:
        return DashboardNamespaceView(
            context_id=context_id,
            cursor=encode_message_log_cursor(rows.position),
            observed_at=observed_at,
            left_by=None,
            oversized_resident_bytes=OVERSIZED_RESIDENT_VARIABLE_BYTES,
        )
    if code_run_id is None:
        record = next(
            iter(rows.where(CODE_RUN_RECORD, "claim", str(current.claim_id))), None
        )
    records = rows.named(
        CODE_RUN_RECORD, (str(writer.code_run_id) for writer in current.writers)
    )
    return _namespace(
        rows,
        current.observation,
        observed_at=observed_at,
        left_by=None
        if record is None
        else DashboardCodeRunRef(
            context_id=context_id,
            inference_id=code_run_public_execution_id(record),
            code_run_id=DashboardCodeRunId(str(record.code_run_id)),
        ),
        historical=code_run_id is not None,
        lifetimes={item.name: item for item in current.lifetimes},
        writers={
            str(writer.claim_id): (
                _writer_ref(context_id, writer, records.get(str(writer.code_run_id))),
                writer.title,
            )
            for writer in current.writers
        },
    )


type _Writers = dict[str, tuple[DashboardCodeRunRef, str | None]]


def _writer_ref(
    context_id: ContextId, writer: NamespaceWriter, record: CodeRunRecord | None
) -> DashboardCodeRunRef:
    return DashboardCodeRunRef(
        context_id=context_id,
        inference_id=None if record is None else code_run_public_execution_id(record),
        code_run_id=DashboardCodeRunId(str(writer.code_run_id)),
    )


def _handle_since(
    rows: ContextRows,
    item: AgentDataPlaneHandleObservation,
    *,
    has_operation_answer: bool,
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
            subscription = sound_subscription(rows, raw_sub)
            return None if subscription is None else subscription.registered_at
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
    historical: bool,
) -> DashboardNamespaceHandleView:
    reported = item.state.states()
    identity: JsonObject = dict(item.state.identity)
    answer = (
        None
        if historical
        else observe_handle_from_rows(rows, item, observed_at=observed_at)
    )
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
    since = (
        None
        if historical
        else _handle_since(
            rows,
            item,
            has_operation_answer=answer is not None and answer.operation is not None,
        )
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
    lifetimes: dict[str, VariableLifetime],
    historical: bool,
) -> DashboardNamespaceView:
    def writer(identity: str | None) -> tuple[DashboardCodeRunRef | None, str | None]:
        return (None, None) if identity is None else writers.get(identity, (None, None))

    variables = []
    for item in observation.variables:
        ref, title = writer(item.last_changed_step_id)
        omission = item.checkpoint_omission
        life = lifetimes.get(item.public_path)
        variables.append(
            DashboardNamespaceVariableView(
                created_by=None
                if life is None or life.created_by is None
                else DashboardCodeRunId(str(life.created_by)),
                writes=None if life is None else life.writes,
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
        removed=tuple(
            DashboardRemovedVariable(
                name=item.name,
                created_by=None
                if item.created_by is None
                else DashboardCodeRunId(str(item.created_by)),
                removed_by=DashboardCodeRunId(str(item.removed_by)),
                writes=item.writes,
            )
            for item in lifetimes.values()
            if item.removed_by is not None
        ),
        functions=tuple(functions),
        handles=tuple(
            _handle_view(
                rows,
                item,
                observed_at=observed_at,
                historical=historical,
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
    "namespace_view",
    "stated_operations",
    "usage_view",
    "work_transitions",
]
