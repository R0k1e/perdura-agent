"""Disposable measured Run rows, their dependencies and replaceable totals."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass

from perdura.abi.observability import StepObservationView
from perdura.abi.tool.results import ToolCallRecord
from perdura.infra.diagnostics.observability_measurements import (
    ModelIdentityResolver,
    recorded_decision_usage,
    step_observation,
)
from perdura.infra.diagnostics.observation_totals import RunContributions
from perdura.kernel.context.change_coverage import (
    ContextChangeCursor,
    ContextReadSnapshot,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.execution.code_history_compaction import CompactablePrefixMode
from perdura.kernel.execution.operation_history_index import recorded_model_id
from perdura.kernel.messaging.actor_current_state import parse_actor_state_record_key
from perdura.kernel.messaging.actor_state_partitions import ActorStatePartition
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import OperationId, RunId, StepId, StepSeq

_INDEPENDENT_PARTITIONS = frozenset(
    {
        ActorStatePartition.CONTEXT_SETTINGS,
        ActorStatePartition.CONTEXT_PLUGIN_BINDING,
        ActorStatePartition.CONTEXT_PLUGIN_CONFIGURATION,
        ActorStatePartition.CONTEXT_PLUGIN_DISABLEMENT,
        ActorStatePartition.CONTEXT_SECRET_BINDING,
        ActorStatePartition.CONTEXT_SECRET_DISABLEMENT,
        ActorStatePartition.CONTEXT_PERMISSION_RULE,
        ActorStatePartition.CONTEXT_RESOURCE_GRANT,
        ActorStatePartition.CONTEXT_CONVERSATION_INPUT,
        ActorStatePartition.CONTEXT_NAMESPACE_HEAD,
        ActorStatePartition.CONTEXT_RUN_INBOX_FRAME,
        ActorStatePartition.CONTEXT_RUN_INBOX_DELIVERY,
        ActorStatePartition.CONTEXT_WORK_ITEM,
        ActorStatePartition.CONTEXT_SCHEDULE,
        ActorStatePartition.CONTEXT_EVENT_SUBSCRIPTION,
        ActorStatePartition.CONTEXT_REFERENCE,
        ActorStatePartition.CONTEXT_RESOURCE,
        ActorStatePartition.CONTEXT_RESOURCE_EXPORT,
        ActorStatePartition.CONTEXT_DEFINITION_PIN,
        ActorStatePartition.CONTEXT_DELIVERY,
        ActorStatePartition.CONTEXT_DELIVERY_CIRCUIT,
        ActorStatePartition.CONTEXT_COMMUNICATION_ENDPOINT,
        ActorStatePartition.CONTEXT_COMMUNICATION_CHANNEL,
        ActorStatePartition.CONTEXT_COMMUNICATION_MEMBERSHIP,
        ActorStatePartition.CONTEXT_COMMUNICATION_MESSAGE,
        ActorStatePartition.CONTEXT_COMMUNICATION_READ_CURSOR,
    }
)


@dataclass(frozen=True)
class RunProjection:
    cursor: ContextChangeCursor
    rows: Mapping[StepId, StepObservationView]
    calls: Mapping[StepId, tuple[ToolCallRecord, ...]]
    available: frozenset[StepId]
    boundary_id: StepId | None
    boundary: AgentPromptSnapshot | None
    model_steps: Mapping[StepId, str]
    identities: Mapping[str, tuple[str, str]]
    history: tuple[CompactablePrefixMode, StepSeq | None]
    totals: RunContributions


def affected_steps(
    snapshot: ContextReadSnapshot, run_id: RunId, previous: RunProjection | None
) -> set[StepId]:
    state = snapshot.state
    steps = state.steps_of(run_id)
    all_ids = {step.step_id for step in steps}
    if previous is None or snapshot.changes is None:
        return all_ids
    history = state.conversation.code_history
    if previous.history != (
        history.compacted_prefix_mode,
        history.compacted_until_step_index,
    ):
        return all_ids
    affected = all_ids - previous.rows.keys()
    prompt_changes: set[StepId] = set()
    for change in snapshot.changes:
        if change.partition in _INDEPENDENT_PARTITIONS:
            continue
        parts = parse_actor_state_record_key(change.key)
        if len(parts) != 1:
            return all_ids
        key = parts[0]
        match change.partition:
            case ActorStatePartition.CONTEXT_STEP:
                affected.add(StepId(key))
                changed_step = state.find_step(StepId(key))
                if changed_step is not None and changed_step.run_id == run_id:
                    prompt_changes.update(
                        step.step_id for step in steps if step.seq > changed_step.seq
                    )
            case ActorStatePartition.CONTEXT_OPERATION:
                operation = state.operations.get(OperationId(key))
                if operation is None:
                    return all_ids
                origin = state.operations.origin_step_id(operation)
                if origin is not None:
                    affected.add(origin)
                    decision = state.operations.decision_of(origin)
                    if decision is not None and str(decision.operation_id) == key:
                        changed_step = state.find_step(origin)
                        if changed_step is not None and changed_step.run_id == run_id:
                            prompt_changes.update(
                                step.step_id
                                for step in steps
                                if step.seq > changed_step.seq
                            )
            case ActorStatePartition.CONTEXT_STEP_PROMPT:
                # A retained tail also contributes to later prompts in its
                # admitted history window of the same Run.
                changed = state.find_step(StepId(key))
                if changed is None:
                    return all_ids
                prompt_changes.update(
                    step.step_id
                    for step in steps
                    if step.run_id == changed.run_id and step.seq >= changed.seq
                )
            case ActorStatePartition.CONTEXT_PROMPT_DEFINITION:
                # Definition fronts can be used both directly and by retained
                # turns. Rebuild this dependency set, never assume log position
                # alone covers a previously unavailable prompt.
                prompt_changes.update(
                    step.step_id
                    for step in steps
                    if any(
                        record is not None and record.definition_digest == key
                        for record in (
                            state.step_prompts.get(dependent.step_id)
                            for dependent in (
                                step,
                                *state.prior_history_steps(before_seq=step.seq),
                            )
                        )
                    )
                )
            case (
                # Current Steps and Operations copy records whose own history
                # partition changes in the same commit.
                ActorStatePartition.CONTEXT_CURRENT_STEP
                | ActorStatePartition.CONTEXT_CURRENT_OPERATION
                | ActorStatePartition.CONTEXT_RUN
                | ActorStatePartition.CONTEXT_METADATA
                | ActorStatePartition.CONTEXT_CONVERSATION
                | ActorStatePartition.CONTEXT_RUN_NAME
            ):
                pass
            case _:
                if change.partition not in _INDEPENDENT_PARTITIONS:
                    return all_ids
    affected.update(prompt_changes)
    return affected & all_ids


@dataclass(frozen=True)
class MeasuredChanges:
    rows: Mapping[StepId, StepObservationView]
    available: frozenset[StepId]
    boundary_id: StepId | None
    boundary: AgentPromptSnapshot | None


def measure_step(
    state: ContextState,
    step: StepProjection,
    prompt: AgentPromptSnapshot | None,
    predecessor: AgentPromptSnapshot | None,
    identities: Mapping[str, tuple[str, str]],
) -> StepObservationView:
    return step_observation(
        context_id=state.record.context_id,
        state=state,
        step=step,
        decision=state.operations.decision_of(step.step_id),
        snapshot=prompt,
        previous_snapshot=predecessor,
        resolve_model_identity=identities.__getitem__,
    )


def project_rows(
    snapshot: ContextReadSnapshot,
    run_id: RunId,
    previous: RunProjection | None,
    affected: set[StepId],
    measured: MeasuredChanges,
    identities: Mapping[str, tuple[str, str]],
) -> RunProjection:
    state = snapshot.state
    rows = {} if previous is None else dict(previous.rows)
    calls = {} if previous is None else dict(previous.calls)
    available = set(measured.available)
    totals = RunContributions() if previous is None else deepcopy(previous.totals)
    model_steps = {} if previous is None else dict(previous.model_steps)
    steps = state.steps_of(run_id)
    current_ids = {step.step_id for step in steps}
    for removed in rows.keys() - current_ids:
        totals.add(rows.pop(removed), calls.pop(removed), -1)
        available.discard(removed)
        model_steps.pop(removed, None)
    for step in steps:
        step_id = step.step_id
        if step_id in affected:
            decision = state.operations.decision_of(step_id)
            row = measured.rows[step_id]
            if step_id in rows:
                totals.add(rows[step_id], calls[step_id], -1)
            recorded_calls = () if step.execution is None else step.execution.tool_calls
            totals.add(row, recorded_calls)
            rows[step_id] = row
            calls[step_id] = recorded_calls
            model_steps.pop(step_id, None)
            recorded = None if decision is None else recorded_decision_usage(decision)
            if recorded is not None:
                model_steps[step_id] = str(recorded[0].model_id)
        elif previous is not None and step_id in model_steps:
            model_id = model_steps[step_id]
            if identities[model_id] != previous.identities[model_id]:
                row = rows[step_id]
                if row.usage is not None:
                    provider, model = identities[model_id]
                    rows[step_id] = row.model_copy(
                        update={
                            "usage": row.usage.model_copy(
                                update={"provider": provider, "model_name": model}
                            )
                        }
                    )
    return RunProjection(
        cursor=snapshot.cursor,
        rows=rows,
        calls=calls,
        available=frozenset(available),
        boundary_id=measured.boundary_id,
        boundary=measured.boundary,
        model_steps=model_steps,
        identities=identities,
        history=(
            state.conversation.code_history.compacted_prefix_mode,
            state.conversation.code_history.compacted_until_step_index,
        ),
        totals=totals,
    )


def model_identities(
    state: ContextState,
    run_id: RunId,
    resolve: ModelIdentityResolver,
    previous: RunProjection | None,
    affected: set[StepId],
) -> dict[str, tuple[str, str]]:
    ids = set() if previous is None else set(previous.identities)
    ids.update(
        {
            model_id
            for step_id in affected
            if (decision := state.operations.decision_of(step_id)) is not None
            and (model_id := recorded_model_id(decision)) is not None
        }
    )
    return {model_id: resolve(model_id) for model_id in ids}
