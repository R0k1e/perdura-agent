from __future__ import annotations

import time

import pytest
from fastapi.routing import APIRoute
from helpers.conversation_state import conversation_of
from helpers.long_context_history import long_context
from helpers.mock_provider import execute_python_completion
from helpers.step_prompts import step_prompt_state
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.agent_context import (
    AgentDataPlaneNamespaceObservation,
    AgentDataPlaneSection,
    AgentDataPlaneSectionKind,
    AgentPromptWindowPolicy,
    SectionPlacement,
    TimezonePolicy,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.provider import CostBasis, UsageMetrics
from perdura.api.http.dashboard.diagnostics import router as runtime_router
from perdura.infra.diagnostics.inference_usage import build_usage_view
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
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.execution.step_prompt_state import StepPromptState
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)

_CONTEXT_ID = ContextId("long-context")
_RUN_ID = RunId("run-0")

_RECORDED_PROMPTS: dict[StepId, AgentPromptSnapshot] = {}


_BASE = long_context(runs=1, steps_per_run=1, messages_per_run=0).state


def _context_state(
    *,
    steps: tuple[StepProjection, ...],
    operations: NativeOperationState,
    step_prompts: StepPromptState | None = None,
    log_position: LogPosition | None = None,
) -> ContextState:
    completed_steps = tuple(
        step
        if step.terminal is not None
        else step.model_copy(
            update={
                "terminal": StepTerminal(
                    kind=StepTerminalKind.COMPLETED,
                    output=StepOutput(value=None),
                    error=None,
                ),
                "terminal_message_id": MessageId(f"{step.step_id}:completed"),
                "terminal_at": OccurredAt(1.0),
            }
        )
        for step in steps
    )
    return ContextState(
        record=_BASE.record,
        communication=_BASE.communication,
        runs=(
            _BASE.runs[0].model_copy(
                update={"step_ids": tuple(step.step_id for step in completed_steps)}
            ),
        ),
        steps=completed_steps,
        conversation=conversation_of(completed_steps),
        operations=operations,
        step_prompts=StepPromptState() if step_prompts is None else step_prompts,
        log_position=LogPosition(0) if log_position is None else log_position,
    )


def _prompts_for(
    operations: tuple[NativeOperationRecord, ...],
) -> StepPromptState:
    """The context.step_prompt slice these exact recorded decisions left behind."""

    return step_prompt_state(
        *(
            (operation.origin.step_id, _RECORDED_PROMPTS[operation.origin.step_id])
            for operation in operations
            if isinstance(operation.origin, StepOperationOrigin)
            and operation.origin.step_id in _RECORDED_PROMPTS
        )
    )


class _Runtime:
    def __init__(self, state: ContextState) -> None:
        self._state = state

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert context_id == ContextId("long-context")
        return self._state

    def context_ids(self) -> tuple[ContextId, ...]:
        return (ContextId("long-context"),)


class _CountingRuntime:
    """Report how many times a Context's history was read."""

    def __init__(self, inner: _Runtime) -> None:
        self._inner = inner
        self.snapshot_calls = 0

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        self.snapshot_calls += 1
        return await self._inner.snapshot(context_id)

    def context_ids(self) -> tuple[ContextId, ...]:
        return self._inner.context_ids()


def _snapshot(
    *,
    step_index: int,
    base: str = "base",
    extra_sections: tuple[AgentDataPlaneSection, ...] = (),
) -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        definition_change_pending=False,
        observation_is_call_result=False,
        current_step_index=None,
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_visible_messages=(),
        window_policy=AgentPromptWindowPolicy.for_recorded_window(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=None,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content=(
            f'{{"base_instructions":["{base}"],"static_tool_prompt":""}}'
        ),
        context_prefix=ContextPrefix(
            sections=(
                AgentDataPlaneSection(
                    kind=AgentDataPlaneSectionKind.CONTEXT,
                    title="Context",
                    body='{"name":"diagnostic Context"}',
                    placement=SectionPlacement.DEFINITION,
                ),
                *extra_sections,
            ),
        ),
        retained_turns=(),
        current_mailbox_content=f"step-{step_index}",
        current_inbox_message_ids=(),
        timezone_policy=TimezonePolicy(),
    )


def _operation(
    index: int,
    *,
    input_tokens: int,
    cached_input_tokens: int,
    cache_write_input_tokens: int | None = None,
    base: str = "base",
    terminal_at: float = 2.0,
    extra_sections: tuple[AgentDataPlaneSection, ...] = (),
) -> NativeOperationRecord:
    completion = execute_python_completion(
        f"Recording step {index}.",
        f"step_{index} = True",
        usage=UsageMetrics(
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            cache_write_input_tokens=cache_write_input_tokens,
            output_tokens=10,
            total_tokens=input_tokens + 10,
            total_cost=0.0,
        ),
    )
    # One commit writes the compact operation and the Step's own prompt
    # record together, so a fixture that records a decision records both.
    _RECORDED_PROMPTS[StepId(f"step-{index}")] = _snapshot(
        step_index=index,
        base=base,
        extra_sections=extra_sections,
    )
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(f"decision-{index}"),
        context_id=_CONTEXT_ID,
        run_id=RunId("run-0"),
        origin=StepOperationOrigin(step_id=StepId(f"step-{index}")),
        request=SyscallRequest(
            name=MODEL_INFER_SYSCALL,
            result_authority=MessageAuthority.RUNTIME,
            arguments={
                "driver": {
                    "kind": "llm",
                    "model_id": "configured-model",
                    "description": "Do the work.",
                },
                "parser_version": "python-tag-v1",
            },
        ),
        request_message_id=MessageId(f"decision-{index}-requested"),
        requested_at=OccurredAt(terminal_at - 1.0),
        deadline_at=OccurredAt(30.0),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId(f"decision-{index}-succeeded"),
        terminal_at=OccurredAt(terminal_at),
        result=SyscallResult(
            value=completion.model_dump(mode="json"),
        ),
    )


def _runtime() -> _Runtime:
    now = time.time()
    operations = (
        _operation(0, input_tokens=100, cached_input_tokens=0, terminal_at=now - 30),
        _operation(1, input_tokens=120, cached_input_tokens=60, terminal_at=now - 29),
        _operation(
            2,
            input_tokens=80,
            cached_input_tokens=40,
            base="changed",
            terminal_at=now - 28,
        ),
    )
    steps = tuple(
        StepProjection(
            step_id=operation.origin.step_id,
            context_id=_CONTEXT_ID,
            run_id=operation.run_id,
            seq=StepSeq(index),
            attempt=AttemptOrdinal(1),
            started_message_id=MessageId(f"step-{index}-started"),
            started_at=OccurredAt(now - 30 + index),
            inbox_message_ids=(),
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=None),
                error=None,
            ),
            terminal_message_id=MessageId(f"{operation.origin.step_id}:completed"),
            terminal_at=OccurredAt(1.0),
        )
        for index, operation in enumerate(operations)
    )
    return _Runtime(
        _context_state(
            steps=steps,
            operations=NativeOperationState(operations=operations),
            step_prompts=_prompts_for(operations),
        )
    )


def _resolve_model(model_id: str) -> tuple[str, str]:
    assert model_id == "configured-model"
    return "openai", "gpt-5.5"


def _cache_runtime(
    specs: tuple[tuple[int, str], ...],
    *,
    modes: tuple[StepMode, ...] | None = None,
    cache_writes: tuple[int | None, ...] | None = None,
) -> _Runtime:
    operations = tuple(
        _operation(
            index,
            input_tokens=100,
            cached_input_tokens=cached,
            base=prefix,
            cache_write_input_tokens=None
            if cache_writes is None
            else cache_writes[index],
        )
        for index, (cached, prefix) in enumerate(specs)
    )
    steps = tuple(
        StepProjection(
            step_id=operation.origin.step_id,
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            seq=StepSeq(index),
            mode=StepMode.NORMAL if modes is None else modes[index],
            attempt=AttemptOrdinal(1),
            started_message_id=MessageId(f"cache-start-{index}"),
            started_at=OccurredAt(1),
            inbox_message_ids=(),
        )
        for index, operation in enumerate(operations)
    )
    return _Runtime(
        _context_state(
            steps=steps,
            operations=NativeOperationState(operations=operations),
            step_prompts=_prompts_for(operations),
        )
    )


@pytest.mark.anyio
async def test_dashboard_observability_uses_committed_operations_and_stable_prefixes() -> (
    None
):
    view = await build_usage_view(
        _cache_runtime(((0, "stable"), (20, "stable"), (10, "changed"))),
        _resolve_model,
        unstable_prefix_limit=20,
    )
    assert view.summary.step_count == 3
    assert view.summary.total_cached_input_tokens == 30
    assert view.by_model[0].provider == "openai"
    assert view.unstable_prefixes[0].stable_prefix_fingerprint_count == 2
    assert view.unstable_prefixes[0].context_id == _CONTEXT_ID
    assert view.unstable_prefixes[0].run_id == _RUN_ID


@pytest.mark.anyio
async def test_cache_rates_group_by_step_mode_and_use_reported_counts() -> None:
    view = await build_usage_view(
        _cache_runtime(
            ((20, "base"), (40, "base"), (80, "base"), (0, "base")),
            modes=(
                StepMode.NORMAL,
                StepMode.NORMAL,
                StepMode.MAINTENANCE,
                StepMode.COMPRESSION,
            ),
            cache_writes=(10, None, 0, None),
        ),
        _resolve_model,
        unstable_prefix_limit=20,
    )
    assert [
        (item.mode, item.inference_count, item.cache_hit_rate, item.cache_write_rate)
        for item in view.by_step_mode
    ] == [
        (StepMode.NORMAL, 2, 0.3, 0.1),
        (StepMode.MAINTENANCE, 1, 0.8, 0.0),
        (StepMode.COMPRESSION, 1, 0.0, None),
    ]


@pytest.mark.anyio
async def test_changed_stable_prefix_is_distinguished_from_a_warm_cache_hit() -> None:
    changed = await build_usage_view(
        _cache_runtime(((0, "stable"), (20, "stable"), (10, "changed"))),
        _resolve_model,
        unstable_prefix_limit=20,
    )
    stable = await build_usage_view(
        _cache_runtime(((0, "stable"), (20, "stable"), (10, "stable"))),
        _resolve_model,
        unstable_prefix_limit=20,
    )
    assert len(changed.unstable_prefixes) == len(stable.unstable_prefixes) == 1
    assert changed.unstable_prefixes[0].stable_prefix_fingerprint_count == 2
    assert stable.unstable_prefixes[0].stable_prefix_fingerprint_count == 1
    assert (
        changed.unstable_prefixes[0].realized_hit_step_count
        == stable.unstable_prefixes[0].realized_hit_step_count
        == 2
    )


@pytest.mark.anyio
async def test_warm_cache_hits_accumulate_in_the_public_prompt_cache_metrics() -> None:
    view = await build_usage_view(
        _cache_runtime(((0, "stable"), (20, "stable"), (10, "stable"))),
        _resolve_model,
        unstable_prefix_limit=20,
    )
    assert view.summary.step_count == 3
    assert view.summary.realized_hit_step_count == 2
    assert view.summary.total_cached_input_tokens == 30
    assert view.summary.total_input_tokens == 300
    assert view.summary.total_uncached_input_tokens == 270
    assert view.by_model[0].realized_hit_step_count == 2
    assert view.by_model[0].total_cached_input_tokens == 30


@pytest.mark.anyio
async def test_injected_provider_identity_does_not_change_metric_semantics() -> None:
    runtime = _cache_runtime(((0, "stable"), (20, "stable"), (10, "changed")))

    def other_provider(model_id: str) -> tuple[str, str]:
        assert model_id == "configured-model"
        return "other-provider", "other-model"

    original = await build_usage_view(runtime, _resolve_model, unstable_prefix_limit=20)
    injected = await build_usage_view(runtime, other_provider, unstable_prefix_limit=20)
    assert original.summary == injected.summary
    assert (injected.by_model[0].provider, injected.by_model[0].model_name) == (
        "other-provider",
        "other-model",
    )
    assert (original.by_model[0].provider, original.by_model[0].model_name) == (
        "openai",
        "gpt-5.5",
    )
    assert injected.by_model[0].step_count == original.by_model[0].step_count
    assert (
        injected.by_model[0].realized_hit_step_count
        == original.by_model[0].realized_hit_step_count
    )
    assert injected.by_model[0].cache_hit_rate == original.by_model[0].cache_hit_rate


def test_runtime_router_does_not_expose_observability_queries() -> None:
    paths = {
        route.path for route in runtime_router.routes if isinstance(route, APIRoute)
    }

    assert paths == {
        "/ui-api/v1/runtime/provider-models",
        "/ui-api/v1/runtime/model-price",
    }


@pytest.mark.anyio
async def test_usage_projections_derive_from_recorded_model_operations() -> None:
    runtime = _runtime()

    view = await build_usage_view(runtime, _resolve_model, unstable_prefix_limit=20)

    summary = view.summary
    history = view.history
    by_model = view.by_model

    assert summary.model_dump() == {
        "step_count": 3,
        "realized_hit_step_count": 2,
        "total_input_tokens": 300,
        "total_cached_input_tokens": 100,
        "total_cache_write_input_tokens": 0,
        "total_uncached_input_tokens": 200,
        "total_output_tokens": 30,
        "cache_hit_rate": 1 / 3,
        "total_cost": 0.0,
        "cost_basis": CostBasis.NONE,
        "includes_subscription": False,
    }
    assert sum(bucket.step_count for bucket in history) == 3
    assert sum(bucket.cached_input_tokens for bucket in history) == 100
    assert [row.model_dump() for row in by_model] == [
        {
            "provider": "openai",
            "model_name": "gpt-5.5",
            "step_count": 3,
            "realized_hit_step_count": 2,
            "total_input_tokens": 300,
            "total_cached_input_tokens": 100,
            "total_cache_write_input_tokens": 0,
            "cache_hit_rate": 1 / 3,
            "total_cost": 0.0,
            "cost_basis": CostBasis.NONE,
            "includes_subscription": False,
        }
    ]


@pytest.mark.anyio
async def test_prefix_fingerprint_ignores_step_index_and_detects_prefix_change() -> (
    None
):
    rows = (
        await build_usage_view(_runtime(), _resolve_model, unstable_prefix_limit=20)
    ).unstable_prefixes

    assert [row.model_dump() for row in rows] == [
        {
            "context_id": "long-context",
            "run_id": "run-0",
            "provider": "openai",
            "model_name": "gpt-5.5",
            "stable_prefix_fingerprint_count": 2,
            "realized_hit_step_count": 2,
            "cache_hit_rate": 1 / 3,
        }
    ]


@pytest.mark.anyio
async def test_prompt_cache_projection_excludes_operation_without_snapshot() -> None:
    """An inference whose Step recorded no prompt contributes no observation.

    The native Step has an empty `context.step_prompt` slice. Its inference
    usage remains recorded, but without a measured prefix it contributes no
    prompt-cache observation.
    """

    operation = _operation(0, input_tokens=10, cached_input_tokens=0).model_copy(
        update={
            "request": SyscallRequest(
                name=MODEL_INFER_SYSCALL,
                result_authority=MessageAuthority.RUNTIME,
                arguments={
                    "driver": {
                        "kind": "llm",
                        "model_id": "configured-model",
                        "description": "Do the work.",
                    },
                    "parser_version": "python-tag-v1",
                },
            )
        }
    )
    step = StepProjection(
        step_id=operation.origin.step_id,
        context_id=_CONTEXT_ID,
        run_id=operation.run_id,
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId("step-0-started"),
        started_at=OccurredAt(time.time()),
        inbox_message_ids=(),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=StepOutput(value=None), error=None
        ),
        terminal_message_id=MessageId("fixture-completed"),
        terminal_at=OccurredAt(1.0),
    )
    runtime = _Runtime(
        _context_state(
            steps=(step,),
            operations=NativeOperationState(operations=(operation,)),
            step_prompts=StepPromptState(),
        )
    )

    view = await build_usage_view(runtime, _resolve_model, unstable_prefix_limit=20)

    summary = view.summary

    assert summary.step_count == 0


@pytest.mark.anyio
async def test_prompt_cache_projection_reads_the_recorded_step_prompt() -> None:
    """The cache prefix is a closed fact of the Step's own prompt record.

    This series used to validate a whole recorded `AgentPromptSnapshot` out of
    the operation's arguments, and refused a forged one. It decodes no
    snapshot any more -- there is none in the operation to forge -- so the
    contract it protected is now stated positively: the fingerprint the view
    reports is the one the Step's record carries.
    """

    operation = _operation(0, input_tokens=10, cached_input_tokens=0)
    step = StepProjection(
        step_id=operation.origin.step_id,
        context_id=_CONTEXT_ID,
        run_id=operation.run_id,
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId("step-0-started"),
        started_at=OccurredAt(time.time()),
        inbox_message_ids=(),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=StepOutput(value=None), error=None
        ),
        terminal_message_id=MessageId("fixture-completed"),
        terminal_at=OccurredAt(1.0),
    )
    prompts = _prompts_for((operation,))
    recorded = prompts.get(operation.origin.step_id)
    assert recorded is not None and recorded.cache_prefix is not None
    runtime = _Runtime(
        _context_state(
            steps=(step,),
            operations=NativeOperationState(operations=(operation,)),
            step_prompts=prompts,
        )
    )

    view = await build_usage_view(runtime, _resolve_model, unstable_prefix_limit=20)

    assert view.summary.step_count == 1
    assert {(row.provider, row.model_name) for row in view.by_model} == {
        ("openai", "gpt-5.5")
    }


@pytest.mark.anyio
async def test_observations_are_bucketed_by_the_operation_clock() -> None:
    # Two inferences of the same Step, far enough apart to fall in different
    # five-minute buckets. Step clocks are derived and identical within a Step,
    # so a projection reading them would collapse both into one bucket.
    now = time.time()
    step = StepProjection(
        step_id=StepId("step-shared"),
        context_id=_CONTEXT_ID,
        run_id=RunId("run-0"),
        seq=StepSeq(0),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId("step-shared-started"),
        started_at=OccurredAt(now),
        inbox_message_ids=(),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=StepOutput(value=None), error=None
        ),
        terminal_message_id=MessageId("fixture-completed"),
        terminal_at=OccurredAt(1.0),
    )
    early = _operation(
        0, input_tokens=100, cached_input_tokens=0, terminal_at=now - 900
    ).model_copy(update={"origin": StepOperationOrigin(step_id=step.step_id)})
    late = _operation(
        1, input_tokens=100, cached_input_tokens=0, terminal_at=now - 60
    ).model_copy(update={"origin": StepOperationOrigin(step_id=step.step_id)})
    runtime = _Runtime(
        _context_state(
            log_position=LogPosition(1),
            steps=(step,),
            operations=NativeOperationState(operations=(early, late)),
            # Both inferences belong to one Step, and a Step records exactly
            # one prompt, so the pair shares the one record its Step wrote.
            step_prompts=step_prompt_state(
                (step.step_id, _RECORDED_PROMPTS[StepId("step-0")])
            ),
        )
    )

    view = await build_usage_view(runtime, _resolve_model, unstable_prefix_limit=20)

    populated = [bucket for bucket in view.history if bucket.step_count > 0]
    assert len(populated) == 2
    assert sum(bucket.step_count for bucket in populated) == 2


@pytest.mark.anyio
async def test_every_view_comes_from_one_history_read() -> None:
    # The four views describe the same observations, so reading them must not
    # walk a Context once per view.
    runtime = _CountingRuntime(_runtime())

    view = await build_usage_view(runtime, _resolve_model, unstable_prefix_limit=20)

    assert runtime.snapshot_calls == 1
    assert view.summary.step_count == 3
    assert len(view.by_model) >= 1


@pytest.mark.anyio
async def test_usage_view_decodes_a_recorded_third_party_section_kind() -> None:
    """A Step recorded while a Plugin was installed stays readable after it is gone.

    This projection re-parses `AgentPromptSnapshot` on every recorded
    `model.infer` operation and raises on an invalid one, so a closed kind
    vocabulary would take the whole diagnostics page down for one historical
    Step rather than for the Step that carries the unknown name.
    """

    now = time.time()
    recorded = _operation(
        0,
        input_tokens=100,
        cached_input_tokens=0,
        terminal_at=now,
        extra_sections=(
            AgentDataPlaneSection(
                kind="deployment_rules",
                title="Deployment Rules (deploy-rules)",
                body="Promote only on green.",
                placement=SectionPlacement.DEFINITION,
            ),
        ),
    )
    runtime = _Runtime(
        _context_state(
            steps=(
                StepProjection(
                    step_id=recorded.origin.step_id,
                    context_id=_CONTEXT_ID,
                    run_id=recorded.run_id,
                    seq=StepSeq(0),
                    attempt=AttemptOrdinal(1),
                    started_message_id=MessageId("step-0-started"),
                    started_at=OccurredAt(now - 1),
                    inbox_message_ids=(),
                ),
            ),
            operations=NativeOperationState(operations=(recorded,)),
            step_prompts=_prompts_for((recorded,)),
        )
    )

    view = await build_usage_view(runtime, _resolve_model, unstable_prefix_limit=20)

    assert view.summary.step_count == 1
    assert view.summary.total_input_tokens == 100
