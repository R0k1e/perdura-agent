"""One CodeRun as the Dashboard states it, from current Context state."""

from __future__ import annotations

from perdura.abi.execution.run_owned_operations import WorkOperation
from perdura.abi.execution.tool_outcome import TOOL_OUTCOME_SYSCALL
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.app.archived_code_runs import archived_code_run, archived_operations
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_facts import code_run_operations
from perdura.app.operation_views import operation_view
from perdura.app.step_code_runs import (
    step_error,
    step_namespace,
    step_operations,
    step_usage,
)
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
    CodeRunId,
    NamespaceWriter,
    code_run_public_execution_id,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.operations import operation_work_item_id, work_change
from perdura.kernel.execution.usage import (
    turn_calls,
    turn_duration_ms,
)
from perdura.kernel.legacy import steps as legacy_steps
from perdura.primitive.identities import InferenceAddress, OccurredAt, StepId

_TRANSITIONS = {
    WorkOperation.CREATE: DashboardWorkTransitionKind.CREATED,
    WorkOperation.START: DashboardWorkTransitionKind.STARTED,
    WorkOperation.UPDATE: DashboardWorkTransitionKind.REVISED,
    WorkOperation.COMPLETE: DashboardWorkTransitionKind.COMPLETED,
    WorkOperation.CANCEL: DashboardWorkTransitionKind.CANCELLED,
}


def code_run_view(state: ContextState, fact: CodeRunFact) -> DashboardCodeRunView:
    if fact.step is not None:
        usage, inference_ms = step_usage(state, fact.step)
    else:
        usage, inference_ms = None, None
        if fact.turn is not None:
            usage = usage_view(turn_calls(fact.turn))
            inference_ms = turn_duration_ms(fact.turn)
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
        usage=usage,
        inference_ms=inference_ms,
        execution_ms=fact.execution_ms,
        operations=stated_operations(state, fact),
        work_item_transitions=work_transitions(state, fact),
        error=fact.error,
    )


def stated_operations(
    state: ContextState, fact: CodeRunFact
) -> tuple[DashboardOperationView, ...]:
    """The Operations one CodeRun committed, each stated once, in order.

    A Tool call that raised its own Operations also records its outcome; that
    record is shown only for a call nothing else in the ledger shows.
    """

    if fact.step is not None:
        return step_operations(state, fact.step)
    # The calls of a CodeRun a released build ran are in its archive, which
    # only a read of history holds; current state shows its Operations.
    archived = (
        archived_code_run(state, str(fact.code_run_id))
        if state.holds_whole_history
        else None
    )
    if archived is not None:
        return archived_operations(state, archived, fact)
    operations = code_run_operations(state, fact)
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
    state: ContextState, fact: CodeRunFact
) -> tuple[DashboardWorkItemTransitionView, ...]:
    return tuple(
        DashboardWorkItemTransitionView(
            work_item_id=work_item_id, transition=_TRANSITIONS[change]
        )
        for operation in code_run_operations(state, fact)
        if (change := work_change(operation)) is not None
        and (work_item_id := operation_work_item_id(operation)) is not None
    )


def code_run_error(fact: CodeRunFact) -> DashboardCodeRunErrorView | None:
    if fact.step is not None:
        return step_error(
            None if fact.step.terminal is None else fact.step.terminal.error
        )
    settlement = fact.settlement
    if settlement is None or fact.status in {
        DashboardCodeRunStatus.SUCCEEDED,
        DashboardCodeRunStatus.NEEDS_DECISION,
    }:
        return None
    return DashboardCodeRunErrorView(
        summary=fact.error or fact.status.value,
        exception_type=settlement.exception_type,
        traceback=settlement.traceback,
    )


def namespace_view(
    state: ContextState, observed_at: OccurredAt
) -> DashboardNamespaceView:
    """The variables the latest CodeRun that committed its namespace left."""

    cursor = encode_message_log_cursor(state.log_position)
    current = state.code_runs.namespace_view
    if current is not None:
        record = next(
            (
                item
                for item in reversed(state.code_runs.records)
                if item.claim_id == current.claim_id
            ),
            None,
        )
        writers = {
            str(writer.claim_id): (_writer_ref(state, writer), writer.title)
            for writer in current.writers
        }
        return _namespace(
            state,
            current.observed(),
            observed_at=observed_at,
            left_by=None
            if record is None
            else DashboardCodeRunRef(
                context_id=state.record.context_id,
                inference_id=code_run_public_execution_id(record),
                code_run_id=DashboardCodeRunId(str(record.code_run_id)),
            ),
            writers=writers,
        )
    recorded = step_namespace(state)
    if recorded is None:
        return DashboardNamespaceView(
            context_id=state.record.context_id,
            cursor=cursor,
            observed_at=observed_at,
            left_by=None,
        )
    fact, observation = recorded
    return _namespace(
        state,
        observation,
        observed_at=observed_at,
        left_by=fact.ref,
        writers=_step_writers(state, observation),
    )


type _Writers = dict[str, tuple[DashboardCodeRunRef, str | None]]


def _writer_ref(state: ContextState, writer: NamespaceWriter) -> DashboardCodeRunRef:
    record = state.code_runs.record(CodeRunId(str(writer.code_run_id)))
    return DashboardCodeRunRef(
        context_id=state.record.context_id,
        inference_id=None if record is None else code_run_public_execution_id(record),
        code_run_id=DashboardCodeRunId(str(writer.code_run_id)),
    )


def _step_writers(
    state: ContextState, observation: AgentDataPlaneNamespaceObservation
) -> _Writers:
    identities = {
        *(item.last_changed_step_id for item in observation.variables),
        *(item.last_modified_step_id for item in observation.functions),
    }
    writers: _Writers = {}
    for identity in identities:
        step = (
            None
            if identity is None
            else legacy_steps.find_step(state, StepId(identity))
        )
        if step is not None:
            writers[str(identity)] = (
                DashboardCodeRunRef(
                    context_id=step.context_id,
                    inference_id=InferenceAddress(str(step.run_id)),
                    code_run_id=DashboardCodeRunId(str(step.step_id)),
                ),
                None if step.execution is None else step.execution.intent_summary,
            )
        elif identity is not None and (
            record := state.code_runs.record(CodeRunId(str(identity)))
        ):
            # A Step a released build ran is a CodeRun of its Context now.
            writers[str(identity)] = (
                DashboardCodeRunRef(
                    context_id=state.record.context_id,
                    inference_id=code_run_public_execution_id(record),
                    code_run_id=DashboardCodeRunId(str(identity)),
                ),
                None,
            )
    return writers


def _namespace(
    state: ContextState,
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
        context_id=state.record.context_id,
        cursor=encode_message_log_cursor(state.log_position),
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
