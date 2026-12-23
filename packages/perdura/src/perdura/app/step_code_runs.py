"""Executions recorded as Steps, served as the CodeRuns they were.

This is the one place the Step record shape meets the execution contract. It
goes with the Step executor: every reader reaches it through
`perdura.app.code_run_facts` or a branch on `fact.step`.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterator

from perdura.abi.execution.run_wait_reason import RunWaitReasonKind
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationRecord,
)
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.abi.notice.message import Message
from perdura.abi.observability import SpanRecord
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall
from perdura.abi.tool.results import ToolCallRecord
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.model_failure_view import dashboard_model_failure
from perdura.app.operation_views import operation_view, payload_excerpt
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunDetailView,
    DashboardCodeRunErrorView,
    DashboardCodeRunId,
    DashboardCodeRunOrigin,
    DashboardCodeRunStatus,
    DashboardCodeRunView,
    DashboardOperationView,
    DashboardPromptRole,
    DashboardProviderMessageView,
    DashboardReplayedCallView,
    DashboardTextOutputView,
    DashboardTurnUsageView,
)
from perdura.contracts.dashboard.inferences import DashboardInferenceTurnView
from perdura.contracts.messaging.cursor import MessageLogCursor
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.operations import operation_work_item_id
from perdura.kernel.execution.agent_prompt import render_agent_provider_messages
from perdura.kernel.execution.models import StepError
from perdura.kernel.execution.observation_render import executed_line_count
from perdura.kernel.execution.operation_history_index import recorded_model_id
from perdura.kernel.execution.usage import (
    operation_duration_ms,
    step_execution_ms,
)
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.step_prompt import (
    assemble_recorded_prompt,
    state_prompt_namespace,
)
from perdura.kernel.legacy.steps import StepProjection
from perdura.kernel.run.commands import RunWait
from perdura.kernel.run.messages import StepExitRecorded
from perdura.primitive.identities import (
    InferenceAddress,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    StepSeq,
    WorkItemId,
)

_TERMINAL_STATUS = {
    "completed": DashboardCodeRunStatus.SUCCEEDED,
    "failed": DashboardCodeRunStatus.FAILED,
    "error": DashboardCodeRunStatus.FAILED,
    "cancelled": DashboardCodeRunStatus.CANCELLED,
}


def step_number(state: ContextState, seq: StepSeq) -> int:
    """A Step's number among every CodeRun of its Context.

    A CodeRun's stored number counts the Steps and CodeRuns before it, so the
    Steps recorded after some CodeRuns follow them without a gap.
    """

    records = state.code_runs.records
    if not records or seq < records[0].seq:
        return int(seq)
    earlier = bisect_right(
        range(len(records)), int(seq), key=lambda index: records[index].seq - index
    )
    return int(seq) + earlier


def step_status(step: StepProjection) -> DashboardCodeRunStatus:
    """The outcome a Step recorded.

    A `return` that was not taken still ran its code and the Agent continued
    from its output, so it reads as succeeded. One interrupted before its code
    began ran nothing.
    """

    terminal = step.terminal
    if terminal is None:
        return DashboardCodeRunStatus.RUNNING
    if terminal.interrupted_before_code:
        return DashboardCodeRunStatus.INTERRUPTED
    if terminal.error is not None and terminal.error.return_not_taken:
        return DashboardCodeRunStatus.SUCCEEDED
    return _TERMINAL_STATUS[terminal.kind.value]


def step_fact(state: ContextState, step: StepProjection) -> CodeRunFact:
    error = None if step.terminal is None else step.terminal.error
    return CodeRunFact(
        context_id=step.context_id,
        code_run_id=DashboardCodeRunId(str(step.step_id)),
        number=step_number(state, step.seq),
        inference_id=InferenceAddress(str(step.run_id)),
        origin=DashboardCodeRunOrigin.INFERENCE
        if step.mode is StepMode.NORMAL
        else DashboardCodeRunOrigin.MAINTENANCE,
        title=None if step.execution is None else step.execution.intent_summary,
        status=step_status(step),
        submitted_message_id=step.started_message_id,
        submitted_at=step.started_at,
        started_at=step.started_at,
        settled_message_id=step.terminal_message_id,
        settled_at=step.terminal_at,
        work_item_ids=step.work_item_ids,
        error=None if error is None else error.developer.summary,
        execution_ms=step_execution_ms(step),
        step=step,
    )


def find_step_fact(state: ContextState, code_run_id: str) -> CodeRunFact | None:
    step = legacy_steps.find_step(state, StepId(code_run_id))
    return None if step is None else step_fact(state, step)


def work_item_step_facts(
    state: ContextState,
) -> dict[WorkItemId, list[CodeRunFact]]:
    """The Steps each WorkItem records, and the ones whose Operations changed it."""

    recorded: dict[StepId, set[WorkItemId]] = {}
    for item in state.work.items:
        for identity in (item.created_from_step_id, *item.activity_step_ids):
            if identity is not None:
                recorded.setdefault(identity, set()).add(item.work_item_id)
    if not recorded and not int(legacy_steps.next_step_seq(state)):
        return {}
    for operation in state.operations.operations:
        if (work_item_id := operation_work_item_id(operation)) is None:
            continue
        step_id = state.operations.origin_step_id(operation)
        step = None if step_id is None else legacy_steps.find_step(state, step_id)
        if step is not None and step.run_id == operation.run_id:
            recorded.setdefault(step.step_id, set()).add(work_item_id)
    served: dict[WorkItemId, list[CodeRunFact]] = {}
    for step_id, identities in recorded.items():
        fact = step_fact(state, legacy_steps.step_by_id(state, step_id))
        for identity in identities:
            served.setdefault(identity, []).append(fact)
    return served


def step_operations(
    state: ContextState, step: StepProjection
) -> tuple[DashboardOperationView, ...]:
    """A Step's Tool calls, then the Operations no recorded call raised.

    A call whose Operation had not settled when the Step ended states how that
    Operation settled afterwards.
    """

    calls = () if step.execution is None else step.execution.tool_calls
    recorded = frozenset(call.invocation_key for call in calls)
    committed: dict[str, list[MessageId]] = {}
    for operation in state.operations.originated_by_step(step.step_id):
        key = operation.request.invocation_key
        if key in recorded and key is not None and operation.result is not None:
            committed.setdefault(key, []).extend(operation.result.committed_message_ids)
    settled_later: dict[str, OperationRecord] = {}
    unattributed: list[OperationRecord] = []
    for operation in _outlived(state, step):
        key = operation.request.invocation_key
        if key is not None and key in recorded:
            settled_later[key] = operation
        else:
            unattributed.append(operation)
    return (
        *(
            _tool_call(
                call,
                tuple(committed.get(call.invocation_key, ())),
                settled_later.get(call.invocation_key),
            )
            for call in calls
        ),
        *map(operation_view, unattributed),
    )


def _tool_call(
    call: ToolCallRecord,
    committed: tuple[MessageId, ...],
    settled_later: OperationRecord | None,
) -> DashboardOperationView:
    if settled_later is not None:
        return operation_view(settled_later).model_copy(
            update={
                "operation_id": call.invocation_key,
                "parent_operation_id": call.parent_invocation_key,
                "args_excerpt": payload_excerpt(call.args),
                "source_line": call.source_line,
            }
        )
    return DashboardOperationView(
        operation_id=call.invocation_key,
        parent_operation_id=call.parent_invocation_key,
        name=call.tool_name,
        outcome=OperationOutcome.SUCCEEDED
        if call.error is None
        else OperationOutcome.FAILED,
        certainty=OperationOutcomeCertainty.TERMINAL_RESULT,
        args_excerpt=payload_excerpt(call.args),
        result_excerpt=payload_excerpt(call.result),
        error_summary=call.error,
        source_line=call.source_line,
        duration_ms=max(0.0, call.duration_ms),
        committed_message_ids=committed,
    )


def _outlived(state: ContextState, step: StepProjection) -> Iterator[OperationRecord]:
    """Tool Operations that had not settled when the Step that raised them ended."""

    if step.terminal_at is None:
        return
    for operation in state.operations.originated_by_step(step.step_id):
        if operation.request.tool_name is not None and (
            operation.terminal_at is None or operation.terminal_at > step.terminal_at
        ):
            yield operation


def _completion(state: ContextState, step: StepProjection) -> ModelCompletion | None:
    operation = state.operations.decision_of(step.step_id)
    if operation is None or operation.outcome is not OperationOutcome.SUCCEEDED:
        return None
    return ModelCompletion.model_validate(operation.succeeded_result.value)


def step_usage(
    state: ContextState, step: StepProjection
) -> tuple[DashboardTurnUsageView | None, int | None]:
    """What the model call that wrote a Step's code used, and how long it took."""

    operation = state.operations.decision_of(step.step_id)
    if operation is None:
        return None, None
    completion = _completion(state, step)
    usage = None
    if completion is not None:
        usage = DashboardTurnUsageView(
            model_id=recorded_model_id(operation),
            input_tokens=completion.usage.input_tokens or 0,
            cached_input_tokens=completion.usage.cached_input_tokens or 0,
            cache_write_input_tokens=completion.usage.cache_write_input_tokens or 0,
            output_tokens=completion.usage.output_tokens or 0,
        )
    return usage, operation_duration_ms(operation)


def step_detail(
    state: ContextState,
    step: StepProjection,
    view: DashboardCodeRunView,
    *,
    cursor: MessageLogCursor,
    observed_at: OccurredAt,
) -> DashboardCodeRunDetailView:
    completion = _completion(state, step)
    output = None if step.execution is None else step.execution.text_output
    return DashboardCodeRunDetailView(
        code_run=view,
        cursor=cursor,
        observed_at=observed_at,
        code=None if step.execution is None else step.execution.canonical_code,
        stdout=None
        if output is None or not output.display
        else DashboardTextOutputView(
            text=output.display, omitted_characters=output.omitted_characters
        ),
        error=step_error(None if step.terminal is None else step.terminal.error),
        finish_reason=None if completion is None else completion.finish_reason,
    )


def step_turns(
    state: ContextState, run_id: RunId
) -> tuple[DashboardInferenceTurnView, ...]:
    """The model call behind each Step of one Inference."""

    turns = []
    for index, step in enumerate(legacy_steps.steps_of(state, run_id)):
        operation = state.operations.decision_of(step.step_id)
        if operation is None:
            continue
        completion = _completion(state, step)
        usage, duration_ms = step_usage(state, step)
        turns.append(
            DashboardInferenceTurnView(
                turn=index,
                requested_at=operation.requested_at,
                completed_at=operation.terminal_at,
                duration_ms=duration_ms,
                text=None if completion is None else completion.content.strip() or None,
                finish_reason=None if completion is None else completion.finish_reason,
                usage=usage,
                code_run=step_fact(state, step).ref,
            )
        )
    return tuple(turns)


def step_error(error: StepError | None) -> DashboardCodeRunErrorView | None:
    if error is None:
        return None
    return DashboardCodeRunErrorView(
        category=error.category.value,
        summary=error.developer.summary,
        location=error.location,
        executed_line_count=executed_line_count(failure_location=error.location),
        model_failure=dashboard_model_failure(error.model_failure),
        failure_code=error.failure_code,
    )


def step_waited_for_approval(exited: Message) -> bool:
    """Whether a Step ended because its own call waited for an approval."""

    payload = exited.data
    return (
        isinstance(payload, StepExitRecorded)
        and isinstance(payload.transition, RunWait)
        and payload.transition.reason is not None
        and payload.transition.reason.kind is RunWaitReasonKind.APPROVAL_PENDING
    )


def recorded_span_name(name: str) -> str:
    """The name of a span a Step recorded, as a CodeRun's."""

    if name == "step" or name.startswith("step."):
        return f"code_run{name.removeprefix('step')}"
    return name


def recorded_span(span: SpanRecord) -> SpanRecord:
    return span.model_copy(
        update={
            "name": recorded_span_name(span.name),
            "attributes": {
                name.replace("perdura.step_", "perdura.code_run_"): value
                for name, value in span.attributes.items()
            },
        }
    )


def step_prompt(
    state: ContextState, step: StepProjection
) -> tuple[DashboardProviderMessageView, ...] | None:
    """The exact provider messages the decision behind a Step read."""

    if state.operations.decision_of(step.step_id) is None:
        return None
    snapshot = assemble_recorded_prompt(step.step_id, state)
    if snapshot is None:
        return None
    return tuple(
        DashboardProviderMessageView(
            role=DashboardPromptRole(item.role),
            content=item.content,
            tool_calls=tuple(_replayed_call(call) for call in item.tool_calls),
            tool_call_id=item.tool_call_id,
        )
        for item in render_agent_provider_messages(snapshot)
    )


def _replayed_call(call: ModelToolCall) -> DashboardReplayedCallView:
    code = call.arguments.get("code")
    if not isinstance(code, str):
        raise ValueError(
            f"A replayed code call carries its code as a string; call_id={call.call_id!r}"
        )
    return DashboardReplayedCallView(call_id=call.call_id, name=call.name, code=code)


def step_namespace(
    state: ContextState,
) -> tuple[CodeRunFact, AgentDataPlaneNamespaceObservation] | None:
    """The newest namespace a Step observed, and that Step."""

    for step in reversed(legacy_steps.retained_steps(state)):
        observation = (
            None if step.execution is None else step.execution.namespace_observation
        )
        if observation is not None:
            return step_fact(state, step), observation.to_agent_observation()
        prompt = state_prompt_namespace(step.step_id, state)
        if prompt is not None:
            return step_fact(state, step), prompt
    return None


__all__ = [
    "find_step_fact",
    "recorded_span",
    "recorded_span_name",
    "step_detail",
    "step_error",
    "step_fact",
    "step_namespace",
    "step_number",
    "step_operations",
    "step_prompt",
    "step_turns",
    "step_usage",
    "step_waited_for_approval",
    "work_item_step_facts",
]
