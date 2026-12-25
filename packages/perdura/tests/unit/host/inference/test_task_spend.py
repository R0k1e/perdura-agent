"""Behavior of the per-Run spend projection over recorded Context history."""

from __future__ import annotations

import pytest
from helpers.histories_on_rows import released_records, upgraded_model_calls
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
from perdura.kernel.context.request_rows import recorded_requests
from perdura.kernel.execution.models import StepExecutionFacts
from perdura.kernel.execution.usage import (
    JobSpend,
    ModelPrices,
    RecordedRequest,
    spend_of,
)
from perdura.kernel.operation.records import NativeOperationRecord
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


@pytest.mark.parametrize("missing", (True, False))
def test_a_recorded_execution_requires_its_measured_duration(missing: bool) -> None:
    step = released_records("three_steps", "context.step")[0]
    released = step["execution"]
    assert isinstance(released, dict)
    execution = {
        name: value
        for name, value in released.items()
        if name in StepExecutionFacts.model_fields
    }
    StepExecutionFacts.model_validate(execution)
    if missing:
        del execution["execution_ms"]
    else:
        execution["execution_ms"] = None

    with pytest.raises(ValidationError) as refused:
        StepExecutionFacts.model_validate(execution)

    assert refused.value.errors()[0]["loc"] == ("execution_ms",)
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


def _requests(
    operations: tuple[NativeOperationRecord, ...],
) -> tuple[RecordedRequest, ...]:
    """The model requests the rows hold once this released work is upgraded."""

    return upgraded_model_calls(*operations).ask(recorded_requests)


def _spend(
    operations: tuple[NativeOperationRecord, ...], prices: ModelPrices | None = None
) -> JobSpend:
    return spend_of(
        (call for request in _requests(operations) for call in request.calls), prices
    )


def test_a_job_priced_by_the_table_is_billed_the_sum_of_its_requests() -> None:
    state = (
        _decision(step_index=0, cost=1.0, basis=CostBasis.PRICE_TABLE),
        _decision(step_index=1, cost=2.0, basis=CostBasis.PRICE_TABLE),
    )

    spend = _spend(state)

    assert spend.cost_basis is CostBasis.PRICE_TABLE
    assert spend.total_cost == 3.0
    assert spend.usage.input_tokens == 200


def test_a_job_holding_an_estimate_is_an_estimate_even_beside_a_billed_request() -> (
    None
):
    state = (
        _decision(step_index=0, cost=1.0, basis=CostBasis.PRICE_TABLE),
        _decision(step_index=1, cost=2.0, basis=CostBasis.ESTIMATED),
    )

    spend = _spend(state)

    assert spend.cost_basis is CostBasis.ESTIMATED
    assert spend.total_cost == 3.0


def test_a_job_with_one_unpriced_request_has_an_unknown_cost_not_a_partial_sum() -> (
    None
):
    state = (
        _decision(step_index=0, cost=1.0, basis=CostBasis.PRICE_TABLE),
        _decision(step_index=1),
    )

    spend = _spend(state)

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
    state = (
        _decision(step_index=0, cost=1.0, basis=CostBasis.PRICE_TABLE),
        _decision(step_index=1, usage=usage),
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

    spend = _spend(state, ModelPrices(prices))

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
    state = (_decision(step_index=0, usage=usage, model_id=model_id),)
    prices = {
        "example-model": ProviderModelMetadata(
            model_name="example-model",
            provider="openai",
            input_price_per_1m=4.0,
            output_price_per_1m=10.0,
        )
    }

    spend = _spend(state, ModelPrices(prices))

    assert spend.cost_basis is CostBasis.NONE
    assert spend.total_cost is None


def test_a_request_that_never_reached_a_provider_does_not_make_the_cost_unknown() -> (
    None
):
    state = (
        _decision(step_index=0, cost=1.0, basis=CostBasis.PRICE_TABLE),
        _decision(step_index=1, succeeded=False),
    )

    spend = _spend(state)

    assert spend.cost_basis is CostBasis.PRICE_TABLE
    assert spend.total_cost == 1.0
