"""Structured Step views derived from committed Context facts and recorded prompts."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from perdura.abi.execution.run_owned_operations import (
    WorkOperation,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationOutcomeCertainty,
    OperationRecord,
    operation_outcome_certainty,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneHandleObservation,
    AgentDataPlaneNamespaceObservation,
)
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall
from perdura.abi.temporal import resolve_timezone
from perdura.abi.tool.results import ToolCallRecord
from perdura.app.channel_use_cases import endpoint_identity
from perdura.app.handle_contract_port import HandleContractReadPort
from perdura.contracts.dashboard.steps import (
    DashboardCodeHistoryEntryView,
    DashboardFullStateReason,
    DashboardHandleContractView,
    DashboardHandleDiffItemView,
    DashboardHandleDiffView,
    DashboardMailboxItemView,
    DashboardNamespaceCategoryDiffView,
    DashboardNamespaceDiffKind,
    DashboardNamespaceItemDiffView,
    DashboardPromptBlockSizeView,
    DashboardPromptCompositionView,
    DashboardPromptTurnView,
    DashboardReplayedCallView,
    DashboardRunStepView,
    DashboardStateSegmentForm,
    DashboardStepEntryState,
    DashboardStepInstructionFileView,
    DashboardStepNamespaceChangeCountsView,
    DashboardStepNamespaceDiffUnavailableReason,
    DashboardStepResultStatus,
    DashboardStepSkillContextView,
    DashboardStepWakeTriggerView,
    DashboardStepWorkItemContextView,
    DashboardStepWorkItemTransitionView,
    DashboardToolCallAsyncResultView,
    DashboardToolCallView,
    DashboardVariableAttributionView,
    DashboardVariableMemoryView,
    DashboardVariableStepRefView,
    DashboardWakeCategory,
    DashboardWakeInputView,
    DashboardWorkTransitionKind,
)
from perdura.contracts.dashboard.work_items import DashboardWorkItemStepActivityView
from perdura.kernel.communication.models import (
    ContextEndpointDescriptor,
    ImEndpointDescriptor,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.messages import WORK_WAIT_WITHDRAWN
from perdura.kernel.execution.agent_projection import message_preview_text
from perdura.kernel.execution.agent_prompt import (
    AgentPromptSnapshot,
)
from perdura.kernel.execution.agent_prompt_cache import agent_prompt_cache_prefix
from perdura.kernel.execution.agent_prompt_segments import StateSegmentForm
from perdura.kernel.execution.long_text import project_long_text_displays
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.execution.observation_deltas import (
    NamespaceDiffKind,
    NamespaceItemDelta,
    TextSizeDelta,
    handle_deltas_between,
    variable_deltas_between,
)
from perdura.kernel.execution.observation_render import (
    VALUE_EXCERPT_CHARS,
    build_value_excerpt,
    trunc_repr,
)
from perdura.kernel.execution.prompt_composition import (
    control_plane_breakdown,
    estimated_prompt_block_tokens,
    prompt_composition_deltas,
)
from perdura.kernel.execution.return_not_taken import is_return_not_taken
from perdura.kernel.execution.usage import (
    characters_per_token_ratio,
    operation_duration_ms,
    step_execution_ms,
)
from perdura.kernel.execution.variable_memory import OVERSIZED_RESIDENT_VARIABLE_BYTES
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.messages import STEP_EXIT_RECORDED, StepExitRecorded
from perdura.kernel.run.projections import (
    StepProjection,
)
from perdura.primitive.identities import (
    MessageId,
    StepId,
    WorkItemId,
)
from perdura.primitive.json import canonical_json
from perdura.primitive.text import keep_rows
from pydantic import ValidationError

_NAMESPACE_DIFF_CHAR_LIMIT = 2_000


@dataclass(frozen=True)
class _WorkChangeDefinition:
    action: DashboardWorkTransitionKind
    changed_fields: tuple[str, ...]
    before_status: str | None = None
    after_status: str | None = None


_WORK_CHANGE_DEFINITIONS = {
    WorkOperation.CREATE.value: _WorkChangeDefinition(
        action=DashboardWorkTransitionKind.CREATED,
        changed_fields=("goal", "refs"),
        after_status="ready",
    ),
    WorkOperation.START.value: _WorkChangeDefinition(
        action=DashboardWorkTransitionKind.STARTED,
        changed_fields=("phase",),
        before_status="ready",
        after_status="active",
    ),
    WorkOperation.UPDATE.value: _WorkChangeDefinition(
        action=DashboardWorkTransitionKind.REVISED,
        changed_fields=("goal", "done_when"),
    ),
    WorkOperation.COMPLETE.value: _WorkChangeDefinition(
        action=DashboardWorkTransitionKind.COMPLETED,
        changed_fields=("phase", "result"),
        before_status="active",
        after_status="completed",
    ),
    WorkOperation.CANCEL.value: _WorkChangeDefinition(
        action=DashboardWorkTransitionKind.CANCELLED,
        changed_fields=("phase", "active_wait"),
        after_status="cancelled",
    ),
    WorkOperation.REGISTER_WAIT.value: _WorkChangeDefinition(
        action=DashboardWorkTransitionKind.WAIT_REGISTERED,
        changed_fields=("phase", "active_wait"),
        before_status="active",
        after_status="waiting",
    ),
}


def _replayed_call_view(call: ModelToolCall) -> DashboardReplayedCallView:
    """One replayed execute_python call, shown by the code it carried."""

    code = call.arguments.get("code")
    if not isinstance(code, str):
        raise ValueError(
            "step_projection: a replayed Step call carries its code as a "
            f"string; call_id={call.call_id!r} name={call.name!r}"
        )
    return DashboardReplayedCallView(call_id=call.call_id, name=call.name, code=code)


def _mailbox_items_view(
    snapshot: AgentPromptSnapshot,
) -> tuple[DashboardMailboxItemView, ...] | None:
    """Structured mailbox items from the recorded snapshot."""
    if snapshot.current_visible_messages is None:
        return None
    return tuple(
        DashboardMailboxItemView(
            index=index,
            message=message,
            display_at=_format_mailbox_timestamp(
                datetime.fromisoformat(str(message.meta.at)),
                snapshot.timezone_policy.user_timezone,
            ),
        )
        for index, message in enumerate(snapshot.current_visible_messages)
    )


def _format_mailbox_timestamp(value: datetime, timezone_name: str | None) -> str:
    localized_value = value.astimezone(resolve_timezone(timezone_name))
    return localized_value.strftime("%a %Y-%m-%d %H:%M:%S %Z")


def _work_items_view(
    snapshot: AgentPromptSnapshot,
) -> tuple[DashboardStepWorkItemContextView, ...] | None:
    """Structured Work items from the recorded snapshot.

    ``dashboard_assembly`` is ``None`` only for decisions recorded before
    that field existed, or a context-compaction Step; the Dashboard exposes
    no work-item chips for those, it does not reconstruct anything.
    """
    if snapshot.dashboard_assembly is None:
        return None
    return tuple(
        DashboardStepWorkItemContextView(
            work_item_id=assembly.work_item_id,
            goal=assembly.item.goal,
            done_when=assembly.item.done_when,
            phase=assembly.item.phase,
            active_wait=assembly.item.active_wait,
        )
        for assembly in snapshot.dashboard_assembly.work_items
    )


def _skills_view(
    snapshot: AgentPromptSnapshot,
) -> tuple[DashboardStepSkillContextView, ...] | None:
    """Structured Skills paired with their owning Plugin."""
    if snapshot.dashboard_assembly is None:
        return None
    return tuple(
        DashboardStepSkillContextView(
            name=assembly.skill.name,
            content=assembly.skill.content,
            plugin_name=assembly.plugin_name,
        )
        for assembly in snapshot.dashboard_assembly.skills
    )


def _instructions_view(
    snapshot: AgentPromptSnapshot,
) -> tuple[DashboardStepInstructionFileView, ...] | None:
    """Every file a paths declaration was read from, as recorded."""
    if snapshot.dashboard_assembly is None:
        return None
    return tuple(
        DashboardStepInstructionFileView(path=file.path, text=file.text)
        for file in snapshot.dashboard_assembly.instruction_files
    )


def _code_history_entries_view(
    snapshot: AgentPromptSnapshot,
) -> tuple[DashboardCodeHistoryEntryView, ...] | None:
    """Structured Code History entries from the recorded snapshot.

    Reads `DashboardAssemblyFacts.code_history` exactly as `CodeHistoryState`
    recorded it: an entry is frozen when it is appended, so nothing here is
    recomputed from live Step or Run state.
    """
    if snapshot.dashboard_assembly is None:
        return None
    return tuple(
        DashboardCodeHistoryEntryView(
            step_id=entry.step_id,
            step_seq=int(entry.step_index),
            terminal_outcome=DashboardStepResultStatus(entry.terminal_outcome.value),
            intent_summary=entry.intent_summary,
            failure_summary=entry.failure_summary,
            failure_location=entry.failure_location,
            executed_line_count=entry.executed_line_count,
            canonical_code=entry.canonical_code,
        )
        for entry in snapshot.dashboard_assembly.code_history.raw_tail
    )


def _state_form_view(
    snapshot: AgentPromptSnapshot,
) -> tuple[DashboardStateSegmentForm | None, DashboardFullStateReason | None]:
    """Mirror `CurrentState.form`/`.full_reason` onto the Dashboard's own
    closed vocabulary (PROMPT-TAIL-011), read straight from the recorded
    snapshot -- never derived by parsing the `[State @ Step N]` / `[State
    Changes @ Step N]` heading text, which is not even carried as a
    structured field.

    `None` for both when the snapshot carries no state segment at all: a
    pre-split snapshot (`current_state is None`), or one whose
    `current_state` has no sections and whose form is FULL (Step 0 before
    the split, or a Compaction Step) -- a CHANGES form renders its heading
    even with no sections (APPEND-009), so it is never `None` here.
    """
    state = snapshot.current_state
    if state is None:
        return None, None
    if not state.sections and state.form is not StateSegmentForm.CHANGES:
        return None, None
    form = DashboardStateSegmentForm(state.form.value)
    reason = (
        None
        if state.full_reason is None
        else DashboardFullStateReason(state.full_reason.value)
    )
    return form, reason


def _code_history_compacted_until(snapshot: AgentPromptSnapshot) -> int | None:
    """Read the recorded compaction cursor."""
    assembly = snapshot.dashboard_assembly
    if assembly is None:
        return None
    cursor = assembly.code_history.compacted_until_step_index
    return None if cursor is None else int(cursor)


def _handle_contract_views(
    contracts: HandleContractReadPort,
    observations: tuple[AgentDataPlaneHandleObservation, ...],
) -> tuple[DashboardHandleContractView, ...]:
    """Join the observed Resources to the Handle declarations they instantiate.

    The request is a set, so one declaration answers every observation of its
    type; a type this instance no longer declares yields no entry.
    """

    specs = contracts.declared_handle_contracts(
        frozenset(observation.handle_type for observation in observations)
    )
    return tuple(
        DashboardHandleContractView(
            handle_type=spec.handle_type,
            description=spec.description,
            resource_type=spec.resource_type,
            lifecycle_kind=spec.lifecycle_kind,
            identity_fields=spec.identity_fields,
            protocols=tuple(protocol.kind for protocol in spec.protocols),
            methods=spec.methods,
            tier=spec.tier,
        )
        for spec in sorted(specs, key=lambda spec: spec.handle_type)
    )


def _handle_diff_view(
    current_namespace: AgentDataPlaneNamespaceObservation,
    previous_namespace: AgentDataPlaneNamespaceObservation | None,
) -> DashboardHandleDiffView:
    items = [
        DashboardHandleDiffItemView(
            public_path=delta.public_path,
            kind=DashboardNamespaceDiffKind(delta.kind.value),
            previous=delta.previous,
            current=delta.current,
        )
        for delta in handle_deltas_between(current_namespace, previous_namespace)
    ]
    rendered = [_render_handle_diff_item(item) for item in items]
    selected, omitted = keep_rows(
        rendered,
        char_limit=_NAMESPACE_DIFF_CHAR_LIMIT,
    )
    return DashboardHandleDiffView(
        items=tuple(items[: len(selected)]),
        omitted_count=omitted,
    )


def _step_namespace_diffs(
    step: StepProjection,
    snapshot: AgentPromptSnapshot,
) -> tuple[
    DashboardNamespaceCategoryDiffView | None,
    DashboardHandleDiffView | None,
    DashboardStepNamespaceDiffUnavailableReason | None,
]:
    execution = step.execution
    if execution is None or execution.namespace_observation is None:
        reason = (
            DashboardStepNamespaceDiffUnavailableReason.RECORDED_BEFORE_OWN_OBSERVATION
            if step.terminal is not None
            and step.terminal.namespace_manifest_sha256 is not None
            else DashboardStepNamespaceDiffUnavailableReason.NAMESPACE_GENERATION_NOT_PUBLISHED
        )
        return None, None, reason
    current_namespace = execution.namespace_observation.to_agent_observation()
    previous_namespace = snapshot.namespace_observation
    return (
        _namespace_category_diff_view(
            variable_deltas_between(current_namespace, previous_namespace)
        ),
        _handle_diff_view(current_namespace, previous_namespace),
        None,
    )


def _render_handle_diff_item(item: DashboardHandleDiffItemView) -> str:
    observation = item.current or item.previous
    if observation is None:
        raise ValueError(
            "step_projection._render_handle_diff_item: Handle diff has no "
            f"observation; public_path={item.public_path!r} kind={item.kind.value!r}"
        )
    status = observation.state.states().describe()
    if item.kind is DashboardNamespaceDiffKind.CHANGED:
        if item.previous is None or item.current is None:
            raise ValueError(
                "step_projection._render_handle_diff_item: changed Handle "
                f"is missing before/after state; public_path={item.public_path!r}"
            )
        status = (
            f"{item.previous.state.states().describe()}"
            f"->{item.current.state.states().describe()}"
        )
    return (
        f"{item.kind.value} {item.public_path} {observation.handle_type} "
        f"{observation.lifecycle_kind.value} status={status}"
    )


def _namespace_category_diff_view(
    deltas: tuple[NamespaceItemDelta, ...],
) -> DashboardNamespaceCategoryDiffView:
    return DashboardNamespaceCategoryDiffView(
        items=tuple(
            DashboardNamespaceItemDiffView(
                public_path=delta.public_path,
                kind=DashboardNamespaceDiffKind(delta.kind.value),
                type_label=delta.type_label,
                current_excerpt=delta.current_excerpt,
                previous_excerpt=delta.previous_excerpt,
            )
            for delta in deltas
        ),
    )


def _model_completion(
    state: ContextState,
    step: StepProjection,
) -> ModelCompletion | None:
    operation = state.operations.decision_of(step.step_id)
    if operation is None:
        return None
    if operation.outcome is not OperationOutcome.SUCCEEDED:
        return None
    try:
        return ModelCompletion.model_validate(operation.succeeded_result.value)
    except ValidationError as error:
        raise ValueError(
            "step_projection: succeeded model.infer has invalid ModelCompletion; "
            f"operation_id={operation.operation_id!r} error={error}"
        ) from error


def _prompt_block_size_view(
    delta: TextSizeDelta,
    *,
    estimated_tokens: int | None,
) -> DashboardPromptBlockSizeView:
    return DashboardPromptBlockSizeView(
        characters=delta.current.characters,
        character_delta=delta.character_delta,
        estimated_tokens=estimated_tokens,
    )


def _prompt_attribution_inputs(
    state: ContextState,
    operation: OperationRecord | None,
) -> tuple[float, int | None]:
    """The (ratio, measured_input_tokens) TOKEN-ATTRIBUTION-001 needs for one
    Step's own recorded decision operation.

    ``model_id`` reads the exact string this operation's own recorded driver
    carries; a Run that deferred to the instance default (a recorded `None`)
    keys its own bucket here rather than resolving that default, since this
    read-only history projection has no instance-settings access -- a
    narrower ratio than the compaction decision's own resolution, not a wrong
    one, and it degrades to the bootstrap constant exactly as an unseen model
    would.
    """
    if operation is None:
        return characters_per_token_ratio(
            state, state.record.context_id, model_id=""
        ).value, None
    model_id = ""
    arguments = operation.request.arguments
    if isinstance(arguments, dict):
        driver = arguments.get("driver")
        if isinstance(driver, dict):
            recorded_model_id = driver.get("model_id")
            if isinstance(recorded_model_id, str):
                model_id = recorded_model_id
    context_id = state.record.context_id
    ratio = characters_per_token_ratio(state, context_id, model_id=model_id).value
    measured_input_tokens: int | None = None
    if operation.outcome is OperationOutcome.SUCCEEDED:
        try:
            completion = ModelCompletion.model_validate(
                operation.succeeded_result.value
            )
        except ValidationError:
            completion = None
        if completion is not None:
            measured_input_tokens = completion.usage.input_tokens
    return ratio, measured_input_tokens


def prompt_composition_view(
    state: ContextState,
    snapshot: AgentPromptSnapshot,
    previous: AgentPromptSnapshot | None,
    *,
    operation: OperationRecord | None,
) -> DashboardPromptCompositionView:
    """Project the kernel's block sizing; the split is not recomputed here."""
    composition = prompt_composition_deltas(snapshot, previous)
    breakdown = control_plane_breakdown(snapshot)
    ratio, measured_input_tokens = _prompt_attribution_inputs(state, operation)
    estimated = estimated_prompt_block_tokens(
        composition, ratio=ratio, measured_input_tokens=measured_input_tokens
    )
    return DashboardPromptCompositionView(
        static_prompt=_prompt_block_size_view(
            composition.static_prompt, estimated_tokens=estimated.static_prompt
        ),
        data_plane=_prompt_block_size_view(
            composition.data_plane, estimated_tokens=estimated.data_plane
        ),
        control_plane=_prompt_block_size_view(
            composition.control_plane, estimated_tokens=estimated.control_plane
        ),
        stable_prefix_characters=(
            None
            if (cache_prefix := agent_prompt_cache_prefix(snapshot)) is None
            else cache_prefix.stable_prompt_characters
        ),
        extended_prefix_characters=(
            None if cache_prefix is None else cache_prefix.extended_prompt_characters
        ),
        retained_tail_characters=(
            None
            if cache_prefix is None
            else cache_prefix.retained_tail_prompt_characters
        ),
        retained_turns=tuple(
            DashboardPromptTurnView(
                step_seq=turn.step_index,
                mailbox_characters=turn.mailbox_characters,
                completion_characters=turn.completion_characters,
            )
            for turn in breakdown.turns
        ),
        current_mailbox_characters=breakdown.current_mailbox_characters,
        separator_characters=breakdown.separator_characters,
    )


def _variable_memory_view(
    snapshot: AgentPromptSnapshot,
) -> DashboardVariableMemoryView | None:
    """State the sandbox's own memory figures; nothing is measured here."""
    observation = snapshot.namespace_observation
    if observation is None:
        return None
    return DashboardVariableMemoryView(
        total_bytes=observation.variable_memory_total_bytes,
        oversized_resident_bytes=OVERSIZED_RESIDENT_VARIABLE_BYTES,
    )


def _async_result_view(
    operation: OperationRecord,
) -> DashboardToolCallAsyncResultView:
    """Project one outlived Tool syscall; its payload reads as a Variable does."""
    excerpt = (
        build_value_excerpt(
            project_long_text_displays(operation.result.value),
            VALUE_EXCERPT_CHARS,
        )
        if operation.result is not None
        else (None if operation.error is None else operation.error.developer.summary)
    )
    return DashboardToolCallAsyncResultView(
        operation_id=operation.operation_id,
        # A tool-raised syscall always carries the name; the caller filters on it.
        tool_name=str(operation.request.tool_name),
        outcome=operation.outcome,
        outcome_certainty=operation_outcome_certainty(
            operation.phase, operation.outcome
        ),
        excerpt=excerpt,
        settled_at=(
            None if operation.terminal_at is None else float(operation.terminal_at)
        ),
    )


def _outlived_tool_operations(
    state: ContextState,
    step: StepProjection,
) -> tuple[OperationRecord, ...]:
    """Tool syscalls of this Step that had not settled when the Step ended.

    A syscall that settled while the Step was still running is the call's own
    synchronous result and is already carried by its ``ToolCallRecord``. The
    comparison is against recorded clocks only — nothing here infers intent.
    """
    if step.terminal_at is None:
        return ()
    step_end = float(step.terminal_at)
    return tuple(
        operation
        for operation in state.operations.originated_by_step(step.step_id)
        if operation.request.tool_name is not None
        and (operation.terminal_at is None or float(operation.terminal_at) > step_end)
    )


def _committed_messages_by_invocation(
    state: ContextState,
    step: StepProjection,
    recorded_invocation_keys: frozenset[str],
) -> Mapping[str, tuple[MessageId, ...]]:
    """Messages each Tool invocation of this Step committed, in commit order.

    The join is the one that already exists — ``operation.request.invocation_key``
    against a recorded ``ToolCallRecord`` — and the value is the executor's own
    record of what it posted. The free-form syscall result is never read for
    this: its key names vary by syscall, and one of them names the user's reply
    rather than the Message the call sent.
    """
    committed: dict[str, list[MessageId]] = {}
    for operation in state.operations.originated_by_step(step.step_id):
        if operation.result is None or not operation.result.committed_message_ids:
            continue
        invocation_key = operation.request.invocation_key
        if invocation_key is None or invocation_key not in recorded_invocation_keys:
            continue
        committed.setdefault(invocation_key, []).extend(
            operation.result.committed_message_ids
        )
    return {key: tuple(values) for key, values in committed.items()}


def _async_results_by_invocation(
    state: ContextState,
    step: StepProjection,
    recorded_invocation_keys: frozenset[str],
) -> tuple[
    Mapping[str, tuple[DashboardToolCallAsyncResultView, ...]],
    tuple[DashboardToolCallAsyncResultView, ...],
]:
    """Split outlived Tool results into per-invocation and Step-level.

    The only join is ``operation.request.invocation_key`` against a recorded
    ``ToolCallRecord``. An operation that names no invocation — one recorded
    before the attribution existed — stays at Step level; reconstructing it
    from ``tool_name`` would look right for a Step with one call of that name
    and be silently wrong for a Step with three.
    """
    attributed: dict[str, list[DashboardToolCallAsyncResultView]] = {}
    unattributed: list[DashboardToolCallAsyncResultView] = []
    for operation in _outlived_tool_operations(state, step):
        view = _async_result_view(operation)
        invocation_key = operation.request.invocation_key
        if invocation_key is None or invocation_key not in recorded_invocation_keys:
            unattributed.append(view)
            continue
        attributed.setdefault(invocation_key, []).append(view)
    return (
        {key: tuple(views) for key, views in attributed.items()},
        tuple(unattributed),
    )


def _namespace_change_counts_view(
    step: StepProjection,
) -> DashboardStepNamespaceChangeCountsView | None:
    """Project the recorded per-class counts, or their recorded absence.

    `step.execution` itself being absent and `step.execution.namespace_change_counts`
    being absent are both real "not recorded" states -- a Step with no
    execution recorded has nothing to project, and a Step whose execution was
    recorded before this fact existed carries `None` for it explicitly
    (`StepExecutionRecord.namespace_change_counts`). Neither collapses into a
    zero-valued view.
    """

    if step.execution is None or step.execution.namespace_change_counts is None:
        return None
    counts = step.execution.namespace_change_counts
    return DashboardStepNamespaceChangeCountsView(
        variables=counts.variables,
        functions=counts.functions,
        handles=counts.handles,
    )


def _step_view(
    state: ContextState,
    step: StepProjection,
    wake_log: Mapping[MessageId, PositionedMessage],
) -> DashboardRunStepView:
    completion = _model_completion(state, step)
    decision_operation = state.operations.decision_of(step.step_id)
    terminal = step.terminal
    wake_trigger = _wake_trigger_view(state, step, wake_log)
    recorded_calls = () if step.execution is None else step.execution.tool_calls
    recorded_invocation_keys = frozenset(call.invocation_key for call in recorded_calls)
    attributed, unattributed = _async_results_by_invocation(
        state,
        step,
        recorded_invocation_keys,
    )
    committed_messages = _committed_messages_by_invocation(
        state,
        step,
        recorded_invocation_keys,
    )
    return DashboardRunStepView(
        context_id=step.context_id,
        run_id=step.run_id,
        step_seq=int(step.seq),
        step_id=step.step_id,
        agent_summary=(
            None if step.execution is None else step.execution.intent_summary
        ),
        namespace_change_counts=_namespace_change_counts_view(step),
        status=step_result_status(step).value,
        mode=step.mode,
        attempt=int(step.attempt),
        wake_trigger=wake_trigger,
        tool_calls=tuple(
            _tool_call_view(
                call,
                attributed.get(call.invocation_key, ()),
                committed_messages.get(call.invocation_key, ()),
            )
            for call in recorded_calls
        ),
        unattributed_async_results=unattributed,
        work_item_transitions=step_work_item_transitions(state, step),
        error=(
            None
            if terminal is None or terminal.error is None
            else terminal.error.developer.summary
        ),
        input_tokens=(0 if completion is None else completion.usage.input_tokens or 0),
        cached_input_tokens=(
            0 if completion is None else completion.usage.cached_input_tokens or 0
        ),
        cache_write_input_tokens=(
            0 if completion is None else completion.usage.cache_write_input_tokens or 0
        ),
        output_tokens=(
            0 if completion is None else completion.usage.output_tokens or 0
        ),
        inference_ms=(
            None
            if decision_operation is None
            else operation_duration_ms(decision_operation)
        ),
        exec_ms=step_execution_ms(step),
        inference_started_at=(
            None
            if decision_operation is None
            else float(decision_operation.requested_at)
        ),
        admitted_at=float(step.started_at),
        settled_at=(float(step.terminal_at) if step.terminal_at is not None else None),
    )


def _tool_call_view(
    call: ToolCallRecord,
    async_results: tuple[DashboardToolCallAsyncResultView, ...],
    committed_message_ids: tuple[MessageId, ...],
) -> DashboardToolCallView:
    return DashboardToolCallView(
        async_results=async_results,
        committed_message_ids=committed_message_ids,
        invocation_key=call.invocation_key,
        parent_invocation_key=call.parent_invocation_key,
        name=call.tool_name,
        status=("failed" if call.error is not None else "succeeded"),
        args_excerpt=trunc_repr(
            canonical_json(project_long_text_displays(call.args)),
            VALUE_EXCERPT_CHARS,
        ),
        result_excerpt=trunc_repr(
            canonical_json(project_long_text_displays(call.result)),
            VALUE_EXCERPT_CHARS,
        ),
        source_line=call.source_line,
        duration_ms=max(0.0, call.duration_ms),
        error_summary=call.error,
        outcome_certainty=OperationOutcomeCertainty.TERMINAL_RESULT,
    )


def _wake_trigger_view(
    state: ContextState,
    step: StepProjection,
    wake_log: Mapping[MessageId, PositionedMessage],
) -> DashboardStepWakeTriggerView:
    if not step.wake_message_ids:
        return DashboardStepWakeTriggerView(
            entry_state=(
                DashboardStepEntryState.INITIAL
                if state.run(step.run_id).step_ids[:1] == (step.step_id,)
                else DashboardStepEntryState.CONTINUATION
            )
        )
    inputs: list[DashboardWakeInputView] = []
    for message_id in step.wake_message_ids:
        positioned = wake_log.get(message_id)
        if positioned is None:
            raise ValueError(f"Recorded wake Message is unavailable: {message_id}")
        message = positioned[2]
        category = DashboardWakeCategory.SYSTEM
        sender, preview = _describe_wake_source(message)
        posted = message_by_id(state.communication, message_id)
        if posted is not None:
            descriptor = state.communication.endpoint(
                posted.sender_endpoint_id
            ).endpoint.descriptor
            sender = endpoint_identity(state, posted.sender_endpoint_id).display_name
            if isinstance(descriptor, ImEndpointDescriptor):
                category = (
                    DashboardWakeCategory.IM_DASHBOARD
                    if descriptor.platform == "dashboard"
                    else DashboardWakeCategory.IM
                )
            elif (
                isinstance(descriptor, ContextEndpointDescriptor)
                and descriptor.context_id != step.context_id
            ):
                category = DashboardWakeCategory.OTHER_CONTEXT
            preview = message_preview_text(posted, communication=state.communication)
        caused_by = message.meta.caused_by
        if message.meta.name == EVENT_FIRED or (
            caused_by is not None
            and caused_by in wake_log
            and wake_log[caused_by][2].meta.name == EVENT_FIRED
        ):
            category = DashboardWakeCategory.EVENT
        inputs.append(
            DashboardWakeInputView(
                message_id=message_id, category=category, sender=sender, preview=preview
            )
        )
    return DashboardStepWakeTriggerView(
        categories=tuple(dict.fromkeys(item.category for item in inputs)),
        inputs=tuple(inputs),
    )


def _describe_wake_source(message: Message) -> tuple[str, str]:
    name = message.meta.name
    if name == MESSAGE_POSTED:
        return "unknown", "Message content unavailable."
    if name == STEP_EXIT_RECORDED and isinstance(message.data, StepExitRecorded):
        if message.data.terminal.interrupted_before_code:
            return (
                "system",
                "The previous Step was interrupted before it ran; continue the Run.",
            )
        if message.data.terminal.kind in {
            StepTerminalKind.FAILED,
            StepTerminalKind.ERROR,
        }:
            return "system", "The previous attempt failed; retrying."
        return "system", "The previous Step finished; continue the Run."
    if name == HANDLE_READY:
        return "system", "A Handle this Run was waiting on became ready."
    if name == CONTEXT_CHANGED:
        return "system", "Context state this Run can read changed."
    if name == WORK_WAIT_WITHDRAWN:
        return "system", "A Work item wait was withdrawn; continue the Work item."
    parts = str(name).split(".")
    if len(parts) == 3 and parts[0] == "plugin" and parts[2] == "tool_result":
        return "system", "A Plugin tool Run's result arrived; continue the Run."
    return "system", f"External event {name!r} resumed this Run."


def step_result_status(step: StepProjection) -> DashboardStepResultStatus:
    """Read the recorded terminal status, or active while the Step is unsettled.

    A failed terminal whose error is a `return` that was not taken reads as
    partial: the block ran and the Agent continues from its output. A Step
    interrupted before its code began reads as interrupted: nothing ran and
    its Run continued.
    """
    terminal = step.terminal
    if terminal is None:
        return DashboardStepResultStatus.ACTIVE
    if terminal.interrupted_before_code:
        return DashboardStepResultStatus.INTERRUPTED
    if terminal.error is not None and is_return_not_taken(terminal.error):
        return DashboardStepResultStatus.PARTIAL
    return DashboardStepResultStatus(terminal.kind.value)


def step_work_item_transitions(
    state: ContextState,
    step: StepProjection,
) -> tuple[DashboardStepWorkItemTransitionView, ...]:
    """Project one Step's successful, Context-owned Work operations."""
    return tuple(
        DashboardStepWorkItemTransitionView(
            work_item_id=work_item_id,
            transition=change.action,
        )
        for work_item_id, change in _step_work_changes(state, step)
    )


def operation_work_item_transitions(
    state: ContextState,
    operation: OperationRecord,
) -> tuple[DashboardStepWorkItemTransitionView, ...]:
    """Project one committed Work operation through the Step transition authority."""
    return tuple(
        DashboardStepWorkItemTransitionView(
            work_item_id=work_item_id, transition=change.action
        )
        for work_item_id, change in _operation_work_changes(state, operation)
    )


def _step_work_changes(
    state: ContextState,
    step: StepProjection,
) -> tuple[tuple[WorkItemId, _WorkChangeDefinition], ...]:
    changes: list[tuple[WorkItemId, _WorkChangeDefinition]] = []
    for operation in state.operations.originated_by_step(step.step_id):
        if (
            operation.run_id != step.run_id
            or operation.outcome is not OperationOutcome.SUCCEEDED
        ):
            continue
        changes.extend(_operation_work_changes(state, operation))
    return tuple(changes)


def _operation_work_changes(
    state: ContextState,
    operation: OperationRecord,
) -> tuple[tuple[WorkItemId, _WorkChangeDefinition], ...]:
    definition = _WORK_CHANGE_DEFINITIONS.get(str(operation.request.name))
    if definition is None or operation.outcome is not OperationOutcome.SUCCEEDED:
        return ()
    work_item_id = _operation_work_item_id(operation)
    item = state.work.items_by_id()[work_item_id]
    if item.context_id != operation.context_id:
        raise ValueError(
            "step_projection: successful Work operation targets a WorkItem "
            "owned by another Context; "
            f"operation_id={operation.operation_id!r} "
            f"operation_context_id={operation.context_id!r} item_context_id={item.context_id!r}"
        )
    return ((work_item_id, definition),)


def _operation_work_item_id(operation: OperationRecord) -> WorkItemId:
    if str(operation.request.name) == WorkOperation.CREATE.value:
        result = operation.succeeded_result.value
        if not isinstance(result, dict):
            raise ValueError(
                "A successful Work create requires its recorded Handle result"
            )
        identity = result.get("work_item_id")
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError(
                "A successful Work create requires its exact WorkItem identity"
            )
        return WorkItemId(identity)
    arguments = operation.request.arguments
    if not isinstance(arguments, dict):
        raise ValueError(
            "step_projection: successful Work operation arguments must be a "
            "mapping; "
            f"operation_id={operation.operation_id!r} arguments={arguments!r}"
        )
    value = arguments.get("work_item_id")
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            "step_projection: successful Work operation requires a canonical "
            "work_item_id argument; "
            f"operation_id={operation.operation_id!r} value={value!r}"
        )
    return WorkItemId(value)


@dataclass
class _VariableAttributionAccumulator:
    """Mutable per-variable fold state; never crosses this module's boundary.

    `DashboardVariableAttributionView` (frozen, Pydantic) is built once per
    public_path after the fold completes, so intermediate state never becomes
    output — `result = transform(data)`, not reused-in-place accumulation.
    """

    created: DashboardVariableStepRefView | None = None
    last_written: DashboardVariableStepRefView | None = None
    write_step_count: int = 0
    removed: DashboardVariableStepRefView | None = None
    read_steps: list[DashboardVariableStepRefView] = field(default_factory=list)

    def to_view(self, public_path: str) -> DashboardVariableAttributionView:
        return DashboardVariableAttributionView(
            public_path=public_path,
            created=self.created,
            last_written=self.last_written,
            write_step_count=self.write_step_count,
            removed=self.removed,
            read_steps=tuple(self.read_steps),
        )


def variable_attribution(
    observations: Iterable[
        tuple[StepProjection, AgentDataPlaneNamespaceObservation | None]
    ],
) -> tuple[DashboardVariableAttributionView, ...]:
    entries: dict[str, _VariableAttributionAccumulator] = {}
    previous_namespace: AgentDataPlaneNamespaceObservation | None = None
    for step, observation in observations:
        step_ref = DashboardVariableStepRefView(
            step_id=step.step_id,
            step_seq=int(step.seq),
            step_started_at=float(step.started_at),
        )
        for delta in variable_deltas_between(observation, previous_namespace):
            entry = entries.setdefault(
                delta.public_path, _VariableAttributionAccumulator()
            )
            if delta.kind is NamespaceDiffKind.REMOVED:
                entry.removed = step_ref
                continue
            if delta.kind is NamespaceDiffKind.ADDED:
                # A name reappearing after removal starts a fresh scope: its
                # own created Step, not the one it first ever appeared under.
                entry.created = step_ref
                entry.write_step_count = 0
                entry.removed = None
            entry.last_written = step_ref
            entry.write_step_count += 1
        if observation is not None:
            for public_path in observation.read_public_paths:
                entry = entries.setdefault(
                    public_path, _VariableAttributionAccumulator()
                )
                entry.read_steps.append(step_ref)
        previous_namespace = observation
    return tuple(
        entries[public_path].to_view(public_path) for public_path in sorted(entries)
    )


def work_item_step_index(
    state: ContextState,
) -> dict[WorkItemId, tuple[StepProjection, ...]]:
    recorded: dict[StepId, set[WorkItemId]] = {}
    for item in state.work.items:
        for identity in (item.created_from_step_id, *item.activity_step_ids):
            if identity is not None:
                recorded.setdefault(identity, set()).add(item.work_item_id)
    for operation in state.operations.operations:
        if (
            str(operation.request.name) not in _WORK_CHANGE_DEFINITIONS
            or operation.outcome is not OperationOutcome.SUCCEEDED
        ):
            continue
        step_id = state.operations.origin_step_id(operation)
        if step_id is None:
            continue
        step = state.find_step(step_id)
        if step is None or operation.run_id != step.run_id:
            continue
        for identity, _ in _operation_work_changes(state, operation):
            recorded.setdefault(step_id, set()).add(identity)
    selected: dict[WorkItemId, list[StepProjection]] = {}
    for step in sorted(
        (state.step(step_id) for step_id in recorded), key=lambda step: step.seq
    ):
        if step.context_id != state.record.context_id:
            raise ValueError("Work activity Step belongs to another Context")
        state.run(step.run_id)
        for identity in recorded[step.step_id]:
            selected.setdefault(identity, []).append(step)
    return {identity: tuple(steps) for identity, steps in selected.items()}


def work_item_steps(
    state: ContextState, work_item_id: WorkItemId
) -> tuple[StepProjection, ...]:
    return work_item_step_index(state).get(work_item_id, ())


def work_item_activities(
    state: ContextState, work_item_id: WorkItemId
) -> tuple[DashboardWorkItemStepActivityView, ...]:
    return tuple(
        DashboardWorkItemStepActivityView(
            context_id=step.context_id,
            run_id=step.run_id,
            step_id=step.step_id,
            step_seq=int(step.seq),
            transitions=tuple(
                change.action
                for identity, change in _step_work_changes(state, step)
                if identity == work_item_id
            ),
            attributed_tool_calls=(),
            canonical_code=None
            if step.execution is None
            else step.execution.canonical_code,
        )
        for step in work_item_steps(state, work_item_id)
    )
