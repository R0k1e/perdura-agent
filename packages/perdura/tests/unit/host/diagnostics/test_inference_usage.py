from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from helpers.histories_on_rows import (
    HeldInstance,
    open_released,
    upgraded_model_calls,
)
from helpers.mock_provider import execute_python_completion
from helpers.work_rows import queued_inference
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.observability import FailedModelCallsView, MeasuredCostView
from perdura.abi.plugin.provider import CostBasis, UsageMetrics
from perdura.api.http.dashboard.diagnostics import router as runtime_router
from perdura.infra.diagnostics.inference_usage import build_usage_view
from perdura.kernel.execution.step_decision import MODEL_INFER_SYSCALL
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)

_CONTEXT_ID = ContextId("long-context")


def _operation(
    index: int,
    *,
    input_tokens: int,
    cached_input_tokens: int,
    terminal_at: float = 2.0,
    step: str | None = None,
) -> NativeOperationRecord:
    completion = execute_python_completion(
        f"Recording step {index}.",
        f"step_{index} = True",
        usage=UsageMetrics(
            input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens,
            output_tokens=10,
            total_tokens=input_tokens + 10,
            total_cost=0.0,
        ),
    )
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(f"decision-{index}"),
        context_id=_CONTEXT_ID,
        run_id=RunId("run-0"),
        origin=StepOperationOrigin(step_id=StepId(step or f"step-{index}")),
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


def _held(*operations: NativeOperationRecord) -> HeldInstance:
    return HeldInstance((upgraded_model_calls(*operations),))


def _runtime() -> HeldInstance:
    now = time.time()
    return _held(
        _operation(0, input_tokens=100, cached_input_tokens=0, terminal_at=now - 30),
        _operation(1, input_tokens=120, cached_input_tokens=60, terminal_at=now - 29),
        _operation(2, input_tokens=80, cached_input_tokens=40, terminal_at=now - 28),
    )


def _resolve_model(model_id: str) -> tuple[str, str]:
    assert model_id == "configured-model"
    return "openai", "gpt-5.5"


def _cache_runtime(*cached: int) -> HeldInstance:
    return _held(
        *(
            _operation(index, input_tokens=100, cached_input_tokens=tokens)
            for index, tokens in enumerate(cached)
        )
    )


@pytest.mark.anyio
async def test_usage_counts_every_committed_model_call() -> None:
    view = await build_usage_view(_cache_runtime(0, 20, 10), _resolve_model)
    assert view.summary.model_call_count == 3
    assert view.summary.total_cached_input_tokens == 30
    assert view.by_model[0].provider == "openai"


@pytest.mark.anyio
async def test_warm_cache_hits_accumulate_in_the_public_prompt_cache_metrics() -> None:
    view = await build_usage_view(_cache_runtime(0, 20, 10), _resolve_model)
    assert view.summary.model_call_count == 3
    assert view.summary.cache_hit_count == 2
    assert view.summary.total_cached_input_tokens == 30
    assert view.summary.total_input_tokens == 300
    assert view.summary.total_uncached_input_tokens == 270
    assert view.by_model[0].cache_hit_count == 2
    assert view.by_model[0].total_cached_input_tokens == 30


@pytest.mark.anyio
async def test_injected_provider_identity_does_not_change_metric_semantics() -> None:
    runtime = _cache_runtime(0, 20, 10)

    def other_provider(model_id: str) -> tuple[str, str]:
        assert model_id == "configured-model"
        return "other-provider", "other-model"

    original = await build_usage_view(runtime, _resolve_model)
    injected = await build_usage_view(runtime, other_provider)
    assert original.summary == injected.summary
    assert (injected.by_model[0].provider, injected.by_model[0].model_name) == (
        "other-provider",
        "other-model",
    )
    assert (original.by_model[0].provider, original.by_model[0].model_name) == (
        "openai",
        "gpt-5.5",
    )
    assert (
        injected.by_model[0].model_call_count == original.by_model[0].model_call_count
    )
    assert injected.by_model[0].cache_hit_count == original.by_model[0].cache_hit_count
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

    view = await build_usage_view(runtime, _resolve_model)

    summary = view.summary
    history = view.history
    by_model = view.by_model
    unpriced = MeasuredCostView(includes_subscription=False).model_dump()

    assert summary.model_dump() == {
        "model_call_count": 3,
        "unmeasured_call_count": 0,
        "failed_calls": FailedModelCallsView().model_dump(),
        "measured_cost": unpriced,
        "cache_hit_count": 2,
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
    assert sum(bucket.model_call_count for bucket in history) == 3
    assert sum(bucket.cached_input_tokens for bucket in history) == 100
    assert [row.model_dump() for row in by_model] == [
        {
            "provider": "openai",
            "model_name": "gpt-5.5",
            "model_call_count": 3,
            "unmeasured_call_count": 0,
            "failed_calls": FailedModelCallsView().model_dump(),
            "measured_cost": unpriced,
            "cache_hit_count": 2,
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
async def test_observations_are_bucketed_by_the_operation_clock() -> None:
    # Two inferences of the same Step, far enough apart to fall in different
    # five-minute buckets. Step clocks are derived and identical within a Step,
    # so a projection reading them would collapse both into one bucket.
    now = time.time()
    early = _operation(
        0,
        input_tokens=100,
        cached_input_tokens=0,
        terminal_at=now - 900,
        step="step-shared",
    )
    late = _operation(
        1,
        input_tokens=100,
        cached_input_tokens=0,
        terminal_at=now - 60,
        step="step-shared",
    )
    runtime = _held(early, late)

    view = await build_usage_view(runtime, _resolve_model)

    populated = [bucket for bucket in view.history if bucket.model_call_count > 0]
    assert len(populated) == 2
    assert sum(bucket.model_call_count for bucket in populated) == 2


@pytest.mark.anyio
async def test_a_prefix_fault_is_visible_without_counting_it_as_a_call() -> None:
    context = upgraded_model_calls()
    context.write(
        lambda tx: tx.put(
            queued_inference("fault", context_id=_CONTEXT_ID, prefix_changed=True),
            queued_inference("stable", context_id=_CONTEXT_ID),
        )
    )
    view = await build_usage_view(HeldInstance((context,)), _resolve_model)

    assert [fault.inference_id for fault in view.unstable_prefixes] == ["fault"]
    assert view.summary.model_call_count == 0


@pytest.mark.anyio
async def test_every_view_comes_from_one_history_read() -> None:
    # The four views describe the same observations, so reading them must not
    # walk a Context once per view.
    runtime = _runtime()

    view = await build_usage_view(runtime, _resolve_model)

    assert len(runtime.asked) == 1
    assert view.summary.model_call_count == 3
    assert len(view.by_model) >= 1


@pytest.mark.anyio
async def test_an_upgraded_store_counts_each_released_request_once(
    tmp_path: Path,
) -> None:
    released = await open_released("three_steps", tmp_path)

    view = await build_usage_view(released, lambda _model: ("recorded", "model"))

    assert view.summary.model_call_count == 3
    assert view.summary.unmeasured_call_count == 0
    assert view.summary.total_input_tokens == 30
    assert view.summary.total_output_tokens == 15
    # No price was recorded, which is unknown and not a cost of nothing.
    assert view.summary.cost_basis is CostBasis.NONE
    await released.close()
