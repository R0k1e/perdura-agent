"""Behavior of the per-Run spend projection over recorded Context history."""

from __future__ import annotations

import pytest
from helpers.long_context_history import long_context
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallError,
    SyscallErrorCategory,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.provider import (
    CostBasis,
    ModelCompletion,
    ProviderModelMetadata,
    UsageMetrics,
)
from perdura.abi.tool.results import ToolCallRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.usage import (
    job_spend,
    recorded_tool_calls,
    run_compute_ms,
    run_inference_usage,
    step_execution_ms,
    step_inference_ms,
)
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from perdura.primitive.operation_identity import (
    DECISION_OPERATION_ORDINAL,
    derive_operation_id,
)
from pydantic import ValidationError

_CONTEXT_ID = ContextId("long-context")
_RUN_ID = RunId("run-0")
_OTHER_RUN_ID = RunId("run-1")
_BASE_STATE = long_context(runs=2, steps_per_run=8, messages_per_run=0).state


@pytest.mark.parametrize("missing", (True, False))
def test_a_recorded_execution_requires_its_measured_duration(missing: bool) -> None:
    recorded = _step(step_index=0, execution_ms=1.0).model_dump(mode="json")
    execution = recorded["execution"]
    assert isinstance(execution, dict)
    if missing:
        del execution["execution_ms"]
    else:
        execution["execution_ms"] = None

    with pytest.raises(ValidationError) as refused:
        StepProjection.model_validate(recorded)

    assert refused.value.errors()[0]["loc"] == ("execution", "execution_ms")
    assert refused.value.errors()[0]["type"] == ("missing" if missing else "float_type")


def _decision(
    *,
    step_index: int,
    run_id: RunId = _RUN_ID,
    input_tokens: int = 100,
    output_tokens: int = 10,
    cost: float = 0.0,
    basis: CostBasis = CostBasis.NONE,
    requested_at: float = 1.0,
    terminal_at: float | None = 1.25,
    succeeded: bool = True,
    usage: UsageMetrics | None = None,
    model_id: str = "example-model",
) -> NativeOperationRecord:
    completion = ModelCompletion(
        content=f"step {step_index}",
        finish_reason="stop",
        usage=usage
        if usage is not None
        else UsageMetrics(
            input_tokens=input_tokens,
            cached_input_tokens=0,
            output_tokens=output_tokens,
            total_tokens=input_tokens + output_tokens,
            total_cost=cost,
            cost_basis=basis,
        ),
    )
    settled: dict[str, object] = {"phase": OperationPhase.REQUEST_COMMITTED}
    if terminal_at is not None and succeeded:
        settled = {
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.SUCCEEDED,
            "terminal_message_id": MessageId(
                f"decision-{run_id}-{step_index}-succeeded"
            ),
            "terminal_at": OccurredAt(terminal_at),
            "result": SyscallResult(value=completion.model_dump(mode="json")),
        }
    if terminal_at is not None and not succeeded:
        settled = {
            "phase": OperationPhase.SETTLED,
            "outcome": OperationOutcome.FAILED,
            "terminal_message_id": MessageId(f"decision-{run_id}-{step_index}-failed"),
            "terminal_at": OccurredAt(terminal_at),
            "error": SyscallError(
                category=SyscallErrorCategory.EXTERNAL,
                code="provider_failed",
                developer=DeveloperDiagnostic(summary="provider failed"),
                agent_sentence="provider failed",
                details={},
            ),
        }
    step_id = StepId(f"{run_id}:step-{step_index}")
    return NativeOperationRecord.model_validate(
        {
            "operation_id": OperationId(
                derive_operation_id(
                    step_id=str(step_id),
                    operation_ordinal=DECISION_OPERATION_ORDINAL,
                )
            ),
            "host_handle_source_operation_id": None,
            "context_id": _CONTEXT_ID,
            "run_id": run_id,
            "origin": StepOperationOrigin(step_id=step_id),
            "request": SyscallRequest(
                name=SyscallName("model.infer"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"driver": {"model_id": model_id}},
            ),
            "request_message_id": MessageId(
                f"decision-{run_id}-{step_index}-requested"
            ),
            "requested_at": OccurredAt(requested_at),
            "deadline_at": OccurredAt(requested_at + 30.0),
            **settled,
        }
    )


def _step(
    *,
    step_index: int,
    run_id: RunId = _RUN_ID,
    execution_ms: float = 0.0,
    tool_calls: tuple[ToolCallRecord, ...] = (),
    executed: bool = True,
) -> StepProjection:
    step_id = StepId(f"{run_id}:step-{step_index}")
    template = _BASE_STATE.step(step_id)
    execution = template.execution
    if executed and execution is not None:
        execution = execution.model_copy(
            update={"execution_ms": execution_ms, "tool_calls": tool_calls}
        )
    else:
        execution = None
    return template.model_copy(update={"execution": execution})


def _state(
    steps: tuple[StepProjection, ...],
    operations: tuple[NativeOperationRecord, ...] = (),
) -> ContextState:
    base = _BASE_STATE.model_dump(mode="python")
    selected = {step.step_id: step for step in steps}
    base_steps = tuple(
        selected.get(
            step.step_id,
            step.model_copy(
                update={
                    "execution": None,
                }
            ),
        )
        for step in _BASE_STATE.steps
    )
    base["steps"] = base_steps
    base["operations"] = NativeOperationState(operations=operations)
    return ContextState.model_validate(base)


def _tool_call(*, name: str, failed: bool = False) -> ToolCallRecord:
    return ToolCallRecord(
        tool_name=name,
        invocation_key=f"invocation-{name}-{failed}",
        args={},
        result=None if failed else {"ok": True},
        duration_ms=5.0,
        error="boom" if failed else None,
    )


def test_a_run_without_steps_spends_nothing_and_measures_nothing() -> None:
    state = _state(())

    assert run_inference_usage(state, _CONTEXT_ID, _RUN_ID) == UsageMetrics()
    assert recorded_tool_calls(state, run_id=_RUN_ID) == ()
    assert run_compute_ms(state, _RUN_ID) is None


def test_tokens_of_a_run_sum_every_step_it_recorded() -> None:
    state = _state(
        (_step(step_index=0), _step(step_index=1)),
        (
            _decision(step_index=0, input_tokens=100, output_tokens=10),
            _decision(step_index=1, input_tokens=250, output_tokens=30),
        ),
    )

    usage = run_inference_usage(state, _CONTEXT_ID, _RUN_ID)

    assert usage.input_tokens == 350
    assert usage.output_tokens == 40


def test_tokens_of_a_run_exclude_another_runs_inferences() -> None:
    state = _state(
        (
            _step(step_index=0),
            _step(step_index=0, run_id=_OTHER_RUN_ID),
        ),
        (
            _decision(step_index=0, input_tokens=100, output_tokens=10),
            _decision(
                step_index=0,
                run_id=_OTHER_RUN_ID,
                input_tokens=999,
                output_tokens=999,
            ),
        ),
    )

    usage = run_inference_usage(state, _CONTEXT_ID, _RUN_ID)

    assert usage.input_tokens == 100
    assert usage.output_tokens == 10


def test_a_run_whose_only_step_failed_to_infer_spends_no_tokens() -> None:
    state = _state(
        (_step(step_index=0),),
        (_decision(step_index=0, succeeded=False),),
    )

    assert run_inference_usage(state, _CONTEXT_ID, _RUN_ID) == UsageMetrics()


def test_a_mixed_basis_run_reports_tokens_and_withholds_the_cost() -> None:
    state = _state(
        (_step(step_index=0), _step(step_index=1)),
        (
            _decision(step_index=0, cost=1.0, basis=CostBasis.PRICE_TABLE),
            _decision(step_index=1, cost=2.0, basis=CostBasis.ESTIMATED),
        ),
    )

    usage = run_inference_usage(state, _CONTEXT_ID, _RUN_ID)

    assert usage.input_tokens == 200
    assert usage.cost_basis is CostBasis.NONE
    assert usage.total_cost == 0.0


def test_tool_calls_of_a_run_count_failures_alongside_successes() -> None:
    state = _state(
        (
            _step(
                step_index=0,
                tool_calls=(
                    _tool_call(name="info"),
                    _tool_call(name="file.show", failed=True),
                ),
            ),
            _step(step_index=1, executed=False),
            _step(
                step_index=0,
                run_id=_OTHER_RUN_ID,
                tool_calls=(_tool_call(name="shell.run"),),
            ),
        )
    )

    assert len(recorded_tool_calls(state, run_id=_RUN_ID)) == 2
    assert len(recorded_tool_calls(state)) == 3


def test_compute_of_a_run_sums_inference_and_execution_of_every_step() -> None:
    state = _state(
        (
            _step(step_index=0, execution_ms=40.0),
            _step(step_index=1, execution_ms=60.0),
        ),
        (
            _decision(step_index=0, requested_at=1.0, terminal_at=1.25),
            _decision(step_index=1, requested_at=2.0, terminal_at=2.5),
        ),
    )

    assert run_compute_ms(state, _RUN_ID) == 250 + 500 + 40 + 60


def test_compute_is_absent_only_when_no_step_measured_anything() -> None:
    unmeasured = _state(
        (_step(step_index=0, executed=False),),
        (_decision(step_index=0, terminal_at=None),),
    )

    assert run_compute_ms(unmeasured, _RUN_ID) is None


def test_a_measured_zero_is_zero_and_never_absent() -> None:
    measured_zero = _state(
        (_step(step_index=0, execution_ms=0.0),),
        (_decision(step_index=0, terminal_at=None),),
    )

    assert step_execution_ms(measured_zero.steps[0]) == 0
    assert run_compute_ms(measured_zero, _RUN_ID) == 0


def test_a_step_that_never_executed_code_has_no_execution_duration() -> None:
    assert step_execution_ms(_step(step_index=0, executed=False)) is None


def test_compute_keeps_steps_that_were_measured_when_others_were_not() -> None:
    state = _state(
        (
            _step(step_index=0, executed=False),
            _step(step_index=1, execution_ms=75.0),
        ),
        (
            _decision(step_index=0, requested_at=1.0, terminal_at=1.1),
            _decision(step_index=1, terminal_at=None),
        ),
    )

    assert run_compute_ms(state, _RUN_ID) == 100 + 75


def test_a_step_that_never_asked_for_inference_has_no_inference_duration() -> None:
    state = _state((_step(step_index=0),))

    assert state.operations.decision_of(StepId(f"{_RUN_ID}:step-0")) is None
    assert step_inference_ms(state, StepId(f"{_RUN_ID}:step-0")) is None


@st.composite
def _measured_steps(draw: st.DrawStep) -> list[tuple[int | None, float | None]]:
    return draw(
        st.lists(
            st.tuples(
                st.one_of(st.none(), st.integers(min_value=0, max_value=5_000)),
                st.one_of(
                    st.none(),
                    st.floats(
                        min_value=0.0,
                        max_value=5_000.0,
                        allow_nan=False,
                        allow_infinity=False,
                    ),
                ),
            ),
            max_size=8,
        )
    )


@given(measurements=_measured_steps())
def test_run_compute_equals_the_measured_durations_of_its_own_steps(
    measurements: list[tuple[int | None, float | None]],
) -> None:
    steps = tuple(
        _step(
            step_index=index,
            execution_ms=0.0 if execution_ms is None else execution_ms,
            executed=execution_ms is not None,
        )
        for index, (_inference_ms, execution_ms) in enumerate(measurements)
    )
    operations = tuple(
        _decision(
            step_index=index,
            requested_at=0.0,
            terminal_at=None if inference_ms is None else inference_ms / 1000,
        )
        for index, (inference_ms, _execution_ms) in enumerate(measurements)
    )
    state = _state(steps, operations)

    expected = tuple(
        duration
        for inference_ms, execution_ms in measurements
        for duration in (
            inference_ms,
            None if execution_ms is None else round(execution_ms),
        )
        if duration is not None
    )
    total = run_compute_ms(state, _RUN_ID)

    if not expected:
        assert total is None
        return
    assert total is not None
    assert total == sum(expected)
    assert total >= 0


@given(
    tokens=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=10_000),
            st.integers(min_value=0, max_value=10_000),
        ),
        max_size=8,
    )
)
def test_run_tokens_equal_the_sum_of_its_steps(
    tokens: list[tuple[int, int]],
) -> None:
    steps = tuple(_step(step_index=index) for index in range(len(tokens)))
    operations = tuple(
        _decision(step_index=index, input_tokens=input_tokens, output_tokens=output)
        for index, (input_tokens, output) in enumerate(tokens)
    )
    state = _state(steps, operations)

    usage = run_inference_usage(state, _CONTEXT_ID, _RUN_ID)

    if not tokens:
        assert usage.input_tokens is None
        assert usage.output_tokens is None
        return
    assert usage.input_tokens == sum(item for item, _output in tokens)
    assert usage.output_tokens == sum(output for _item, output in tokens)


def test_a_job_priced_by_the_table_is_billed_the_sum_of_its_requests() -> None:
    state = _state(
        (_step(step_index=0), _step(step_index=1)),
        (
            _decision(step_index=0, cost=1.0, basis=CostBasis.PRICE_TABLE),
            _decision(step_index=1, cost=2.0, basis=CostBasis.PRICE_TABLE),
        ),
    )

    spend = job_spend(state, _CONTEXT_ID)

    assert spend.cost_basis is CostBasis.PRICE_TABLE
    assert spend.total_cost == 3.0
    assert spend.usage.input_tokens == 200


def test_a_job_holding_an_estimate_is_an_estimate_even_beside_a_billed_request() -> (
    None
):
    state = _state(
        (_step(step_index=0), _step(step_index=1)),
        (
            _decision(step_index=0, cost=1.0, basis=CostBasis.PRICE_TABLE),
            _decision(step_index=1, cost=2.0, basis=CostBasis.ESTIMATED),
        ),
    )

    spend = job_spend(state, _CONTEXT_ID)

    assert spend.cost_basis is CostBasis.ESTIMATED
    assert spend.total_cost == 3.0


def test_a_job_with_one_unpriced_request_has_an_unknown_cost_not_a_partial_sum() -> (
    None
):
    state = _state(
        (_step(step_index=0), _step(step_index=1)),
        (
            _decision(step_index=0, cost=1.0, basis=CostBasis.PRICE_TABLE),
            _decision(step_index=1),
        ),
    )

    spend = job_spend(state, _CONTEXT_ID)

    assert spend.cost_basis is CostBasis.NONE
    assert spend.total_cost is None
    assert spend.usage.input_tokens == 200


def test_a_job_estimate_includes_the_configured_rates_for_cached_input_and_writes() -> (
    None
):
    usage = UsageMetrics(
        input_tokens=100,
        cached_input_tokens=30,
        cache_write_input_tokens=20,
        output_tokens=10,
    )
    state = _state(
        (_step(step_index=0), _step(step_index=1)),
        (
            _decision(step_index=0, cost=1.0, basis=CostBasis.PRICE_TABLE),
            _decision(step_index=1, usage=usage),
        ),
    )
    prices = {
        "example-model": ProviderModelMetadata(
            model_name="gpt-5.6-sol",
            provider="openai-codex",
            input_price_per_1m=4.0,
            cached_input_price_per_1m=1.0,
            output_price_per_1m=10.0,
        )
    }

    spend = job_spend(state, _CONTEXT_ID, resolve_price=prices.get)

    assert spend.cost_basis is CostBasis.ESTIMATED
    assert spend.total_cost == pytest.approx(1.00043)


@pytest.mark.parametrize(
    ("model_id", "usage"),
    [
        (
            "removed-model",
            UsageMetrics(input_tokens=100, cached_input_tokens=0, output_tokens=10),
        ),
        ("example-model", UsageMetrics()),
    ],
    ids=["model-removed", "no-usage"],
)
def test_a_job_cannot_estimate_cost_without_usage_and_a_registered_model(
    model_id: str,
    usage: UsageMetrics,
) -> None:
    state = _state(
        (_step(step_index=0),),
        (_decision(step_index=0, usage=usage, model_id=model_id),),
    )
    prices = {
        "example-model": ProviderModelMetadata(
            model_name="example-model",
            provider="openai",
            input_price_per_1m=4.0,
            output_price_per_1m=10.0,
        )
    }

    spend = job_spend(state, _CONTEXT_ID, resolve_price=prices.get)

    assert spend.cost_basis is CostBasis.NONE
    assert spend.total_cost is None


def test_a_request_that_never_reached_a_provider_does_not_make_the_cost_unknown() -> (
    None
):
    state = _state(
        (_step(step_index=0), _step(step_index=1)),
        (
            _decision(step_index=0, cost=1.0, basis=CostBasis.PRICE_TABLE),
            _decision(step_index=1, succeeded=False),
        ),
    )

    spend = job_spend(state, _CONTEXT_ID)

    assert spend.cost_basis is CostBasis.PRICE_TABLE
    assert spend.total_cost == 1.0
