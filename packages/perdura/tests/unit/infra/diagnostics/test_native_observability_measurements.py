from __future__ import annotations

import math

import pytest
from helpers.long_context_history import long_context
from helpers.mock_provider import execute_python_completion
from helpers.runtime_context import runtime_context
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    OperationState,
    StepOperationOrigin,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentDataPlaneVariable,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.message import (
    MessageAuthority,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.notice.message_transform import (
    AgentVisibleMessage,
    AgentVisibleMessageMeta,
)
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.observability import StepObservationView, ToolTotalsView
from perdura.abi.plugin.provider import CostBasis, ModelCompletion, UsageMetrics
from perdura.abi.tool.results import ToolCallRecord
from perdura.infra.diagnostics.observability_measurements import (
    build_step_observations,
    tool_statistics,
    tool_totals,
    usage_totals,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_segments import (
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepExecutionRecord,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)


def _visible_message(index: int) -> AgentVisibleMessage:
    return AgentVisibleMessage(
        meta=AgentVisibleMessageMeta(
            message_id=MessageId(f"message-{index}"),
            name=parse_message_name("communication.message_posted"),
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:observability"),
            ),
            authority=MessageAuthority.RUNTIME,
            at="1970-01-01T00:00:01+00:00",
        ),
        data={"text": f"内容-{index}"},
        guide=(f"guide-{index}",),
    )


def _rendered_provider_conversation(snapshot: AgentPromptSnapshot) -> str:
    """These fixtures carry no media, so every message's content is plain
    text; narrow it explicitly rather than assuming the union."""

    contents: list[str] = []
    for message in snapshot.provider_messages:
        assert isinstance(message.content, str)
        contents.append(message.content)
    return "\n".join(contents)


def _snapshot(index: int) -> AgentPromptSnapshot:
    visible = (_visible_message(index),)
    return AgentPromptSnapshot(
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=None,
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=None,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content="system",
        context_prefix=ContextPrefix(
            sections=(
                AgentDataPlaneSection(
                    kind=AgentDataPlaneSectionKind.CONTEXT,
                    title="Me",
                    body=f"plane-{index}",
                    placement=SectionPlacement.DEFINITION,
                ),
            ),
        ),
        retained_turns=(),
        current_mailbox_content=f"mailbox-内容-{index}",
        current_inbox_message_ids=(MessageId(f"message-{index}"),),
        timezone_policy=TimezonePolicy(),
        current_visible_messages=visible,
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(),
            handles=(),
            variables=tuple(
                AgentDataPlaneVariable(
                    public_path=f"value_{variable_index}",
                    value_type="str",
                    bounded_value_excerpt=f"'value-{variable_index}'",
                    estimated_bytes=16,
                )
                for variable_index in range(index + 1)
            ),
            variable_memory_total_bytes=16 * (index + 1),
        ),
    )


def _decision(index: int) -> OperationRecord:
    completion = execute_python_completion(
        f"Recording value {index}.",
        f"value_{index} = {index}",
        usage=UsageMetrics(
            input_tokens=100 * (index + 1),
            cached_input_tokens=50 * index,
            output_tokens=10,
            total_tokens=100 * (index + 1) + 10,
        ),
    )
    return OperationRecord(
        operation_id=OperationId(
            derive_operation_id(
                step_id=f"step-{index}",
                operation_ordinal=DECISION_OPERATION_ORDINAL,
            )
        ),
        context_id=ContextId("long-context"),
        run_id=RunId("run-0"),
        origin=StepOperationOrigin(step_id=StepId(f"step-{index}")),
        request=SyscallRequest(
            name=MODEL_INFER_SYSCALL,
            result_authority=MessageAuthority.RUNTIME,
            arguments={
                "driver": {
                    "kind": "llm",
                    "model_id": "model-1",
                    "description": "Measure the step.",
                },
            },
        ),
        request_message_id=MessageId(f"decision-{index}-requested"),
        deadline_at=OccurredAt(10.0),
        requested_at=OccurredAt(float(index)),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId(f"decision-{index}-succeeded"),
        terminal_at=OccurredAt(float(index) + 0.25),
        result=SyscallResult(
            value=completion.model_dump(mode="json"),
        ),
    )


def _prompts(count: int = 3) -> dict[StepId, AgentPromptSnapshot]:
    """The prompts these Steps recorded, as the caller resolves them cold."""

    return {StepId(f"step-{index}"): _snapshot(index) for index in range(count)}


def _state() -> ContextState:
    steps = tuple(
        StepProjection(
            step_id=StepId(f"step-{index}"),
            context_id=ContextId("long-context"),
            run_id=RunId("run-0"),
            seq=StepSeq(index),
            attempt=AttemptOrdinal(1),
            started_message_id=MessageId(f"step-{index}-started"),
            started_at=OccurredAt(float(index)),
            inbox_message_ids=(),
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=None),
                error=None,
            ),
            terminal_message_id=MessageId(f"step-{index}-completed"),
            terminal_at=OccurredAt(float(index) + 0.5),
            execution=StepExecutionRecord(
                execution_ms=0.0,
                canonical_code=f"value_{index} = {index}",
                runtime_context=runtime_context(
                    step_index=index,
                    context_id=ContextId("long-context"),
                    run_id=RunId("run-0"),
                    step_id=StepId(f"step-{index}"),
                ),
                execution_result=StepOutput(value=None),
                text_output="",
                tool_calls=(
                    ToolCallRecord(
                        tool_name=("info" if index == 0 else "file.show"),
                        invocation_key=f"tool-call-{index}",
                        args={"target": "file"},
                        result={"ok": index == 0},
                        duration_ms=(12.0 if index == 0 else 41.0),
                        error=(None if index == 0 else "missing file"),
                    ),
                ),
            ),
        )
        for index in range(2)
    )
    base = long_context(runs=1, steps_per_run=2, messages_per_run=0).state
    run = base.runs[0].model_copy(
        update={
            "step_ids": tuple(step.step_id for step in steps),
            "admitted_message_id": MessageId("admitted"),
        }
    )
    return base.model_copy(
        update={
            "runs": (run,),
            "steps": steps,
            "operations": OperationState(operations=(_decision(0), _decision(1))),
        }
    )


def test_step_series_sizes_the_whole_provider_conversation_it_asks_for() -> None:
    """The provider conversation is rendered only where a reader states it, and
    the observability series is that reader: its figure is the size of exactly
    what the Provider received."""

    state = _state()
    for step in state.steps_of(RunId("run-0")):
        assert step.execution is not None
        assert step.terminal is not None
        runtime = step.execution.runtime_context.decode()
        assert (runtime.context_id, runtime.run_id, runtime.step_id, runtime.step) == (
            step.context_id,
            step.run_id,
            step.step_id,
            step.seq,
        )
    observations = build_step_observations(
        context_id=ContextId("long-context"),
        state=state,
        run_id="run-0",
        resolve_model_identity=lambda _model_id: ("provider", "model"),
        prompts=_prompts(),
    )

    first_rendered = _rendered_provider_conversation(_snapshot(0))
    second_rendered = _rendered_provider_conversation(_snapshot(1))
    assert observations[0].context is not None
    assert observations[1].context is not None
    assert observations[0].context.provider_messages.current.characters == len(
        first_rendered
    )
    assert observations[1].context.provider_messages.character_delta == (
        len(second_rendered) - len(first_rendered)
    )
    assert observations[1].context.static_prompt.current.characters == len("system")


def test_step_series_reports_context_namespace_mailbox_tools_and_cache() -> None:
    observations = build_step_observations(
        context_id=ContextId("long-context"),
        state=_state(),
        run_id="run-0",
        resolve_model_identity=lambda _model_id: ("provider", "model"),
        prompts=_prompts(),
    )

    assert [step.step_seq for step in observations] == [0, 1]
    assert observations[0].mailbox is not None
    assert observations[0].mailbox.meta is not None
    assert (
        observations[0].mailbox.meta.character_delta
        == observations[0].mailbox.meta.current.characters
    )
    assert observations[1].namespace is not None
    assert observations[1].namespace.variables is not None
    assert observations[1].namespace.variables.count == 2
    assert observations[1].namespace.variables.count_delta == 1
    assert observations[1].mailbox is not None
    assert observations[1].mailbox.structured_sections_available is True
    assert observations[1].mailbox.meta is not None
    assert observations[1].mailbox.data is not None
    assert observations[1].mailbox.guide is not None
    assert observations[1].tools.call_count == 1
    assert observations[1].tools.failed_count == 1
    assert observations[1].usage is not None
    assert observations[1].usage.cache_hit_rate == 0.25
    assert observations[1].timing.inference_ms == 250

    usage = usage_totals(observations)
    tools = tool_totals(_state(), run_id=RunId("run-0"))
    assert usage.input_tokens == 300
    assert usage.cached_input_tokens == 50
    assert usage.cache_hit_rate == 1 / 6
    assert tools.call_count == 2
    assert tools.succeeded_count == 1
    assert tools.failed_count == 1


def _priced_decision(index: int, *, cost: float, basis: CostBasis) -> OperationRecord:
    base = _decision(index)
    completion = ModelCompletion.model_validate(base.succeeded_result.value)
    priced = completion.model_copy(
        update={
            "usage": completion.usage.model_copy(
                update={"total_cost": cost, "cost_basis": basis}
            )
        }
    )
    return base.model_copy(
        update={
            "result": SyscallResult(
                value=priced.model_dump(mode="json"),
            )
        }
    )


def _priced_observations(
    first: CostBasis,
    second: CostBasis,
) -> tuple[StepObservationView, ...]:
    state = _state().model_copy(
        update={
            "operations": OperationState(
                operations=(
                    _priced_decision(0, cost=1.0, basis=first),
                    _priced_decision(1, cost=2.0, basis=second),
                )
            )
        }
    )
    return build_step_observations(
        context_id=ContextId("long-context"),
        state=state,
        run_id="run-0",
        resolve_model_identity=lambda _model_id: ("provider", "model"),
        prompts=_prompts(),
    )


def test_totals_keep_the_cost_while_every_step_shares_one_basis() -> None:
    totals = usage_totals(
        _priced_observations(CostBasis.PRICE_TABLE, CostBasis.PRICE_TABLE)
    )

    assert totals.total_cost == 3.0
    assert totals.cost_basis is CostBasis.PRICE_TABLE


def test_totals_report_tokens_and_withhold_a_mixed_basis_cost() -> None:
    """A billed charge and a local estimate must never read as one number."""
    totals = usage_totals(
        _priced_observations(CostBasis.PRICE_TABLE, CostBasis.ESTIMATED)
    )

    assert totals.input_tokens == 300
    assert totals.cost_basis is CostBasis.NONE
    assert totals.total_cost == 0.0


def test_tool_statistics_preserve_canonical_name_and_duration_distribution() -> None:
    observations = build_step_observations(
        context_id=ContextId("long-context"),
        state=_state(),
        run_id="run-0",
        resolve_model_identity=lambda _model_id: ("provider", "model"),
        prompts=_prompts(),
    )

    info = observations[0].tools.by_name[0]
    failed = observations[1].tools.by_name[0]
    totals = tool_totals(_state(), run_id=RunId("run-0"))

    assert info.name == "info"
    assert info.call_count == 1
    assert info.succeeded_count == 1
    assert info.failed_count == 0
    assert info.total_duration_ms == 12.0
    assert info.mean_duration_ms == 12.0
    assert info.p95_duration_ms == 12.0
    assert failed.name == "file.show"
    assert failed.failed_count == 1
    assert failed.total_duration_ms == 41.0
    assert failed.mean_duration_ms == 41.0
    assert failed.p95_duration_ms == 41.0
    assert totals.by_name == (failed, info)


def test_query_snapshot_with_unavailable_projections_keeps_metrics_unavailable() -> (
    None
):
    query = _snapshot(0).model_copy(
        update={"current_visible_messages": None, "namespace_observation": None}
    )
    state = _state().model_copy(
        update={"operations": OperationState(operations=(_decision(0),))}
    )

    observation = build_step_observations(
        context_id=ContextId("long-context"),
        state=state,
        run_id="run-0",
        resolve_model_identity=lambda _model_id: ("provider", "model"),
        prompts={StepId("step-0"): query},
    )[0]

    assert observation.namespace is not None
    assert observation.namespace.available is False
    assert observation.mailbox is not None
    assert observation.mailbox.structured_sections_available is False
    assert observation.mailbox.total.current.characters > 0


@st.composite
def _tool_call_inputs(draw: st.DrawStep) -> list[tuple[str, float, bool]]:
    return draw(
        st.lists(
            st.tuples(
                st.sampled_from(("info", "file.show", "shell.run")),
                st.floats(
                    min_value=0.0,
                    max_value=100_000.0,
                    allow_nan=False,
                    allow_infinity=False,
                ),
                st.booleans(),
            ),
            min_size=1,
            max_size=20,
        )
    )


@given(inputs=_tool_call_inputs())
def test_tool_statistics_conserves_calls_and_uses_nearest_rank_p95(
    inputs: list[tuple[str, float, bool]],
) -> None:
    calls = tuple(
        ToolCallRecord(
            tool_name=name,
            invocation_key=f"invocation-{index}",
            args={},
            result={"ok": not failed},
            duration_ms=duration,
            error="failed" if failed else None,
        )
        for index, (name, duration, failed) in enumerate(inputs)
    )

    totals = tool_statistics(calls)

    assert totals.call_count == len(calls)
    assert totals.succeeded_count + totals.failed_count == totals.call_count
    assert sum(row.call_count for row in totals.by_name) == totals.call_count
    assert tool_statistics(tuple(reversed(calls))) == totals
    for row in totals.by_name:
        durations = sorted(
            call.duration_ms for call in calls if call.tool_name == row.name
        )
        rank = max(0, math.ceil(len(durations) * 0.95) - 1)
        assert row.p95_duration_ms == durations[rank]
        assert row.mean_duration_ms == sum(durations) / len(durations)


def test_tool_statistics_rejects_non_finite_duration_at_projection_boundary() -> None:
    call = ToolCallRecord.model_construct(
        tool_name="info",
        invocation_key="non-finite",
        args={},
        result=None,
        duration_ms=float("nan"),
    )

    with pytest.raises(ValueError, match="duration must be finite"):
        tool_statistics((call,))


def test_tool_statistics_empty_calls_are_empty_without_a_synthetic_row() -> None:
    assert tool_statistics(()) == ToolTotalsView(
        call_count=0,
        succeeded_count=0,
        failed_count=0,
        by_name=(),
    )
