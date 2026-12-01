"""SingleCallInferenceService returns everything the provider call produced.

The reliability layer between the Step and the retrying provider service may
accept, reject, or retry a completion, but what the provider already produced
-- its reasoning continuity, the usage it measured, the attempts before it --
reaches its caller unchanged.
"""

from __future__ import annotations

import pytest
from helpers.config_service import build_test_runtime_config
from helpers.mock_provider import ScriptedLLMService
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ModelReasoningContinuity,
    ModelToolCall,
    ProviderAttempt,
    ProviderCapability,
    ProviderError,
    ProviderErrorCode,
    UsageMetrics,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.reliability import SingleCallInferenceService
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from returns.result import Result, Success


def _no_provider_capability(provider_name: str) -> ProviderCapability | None:
    del provider_name
    return None


def _service(
    results: list[Result[ModelCompletion, ProviderError]],
) -> SingleCallInferenceService:
    return SingleCallInferenceService(
        config=ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id="m",
            models={"m": ModelConfig(model_name="gpt-test", provider="openai")},
        ),
        model_name="m",
        llm_service=ScriptedLLMService(results),
        provider_capability_resolver=_no_provider_capability,
    )


_TOOL_CALL = ModelToolCall(
    call_id="call-1",
    name="execute_python",
    arguments={"code": "return 1"},
)


@pytest.mark.asyncio
async def test_an_accepted_completion_keeps_its_reasoning_continuity() -> None:
    continuity = ModelReasoningContinuity(
        model_id="m",
        items=[{"type": "reasoning", "id": "rs-1", "summary": []}],
    )
    completion = ModelCompletion(
        content="Returning one.",
        usage=UsageMetrics(input_tokens=10, output_tokens=5, total_tokens=15),
        finish_reason="tool_calls",
        tool_calls=(_TOOL_CALL,),
        reasoning_content="thinking",
        reasoning_continuity=continuity,
    )

    result = await _service([Success(completion)]).complete(
        [{"role": "user", "content": "run one step"}],
        deadline=create_local_deadline(60.0),
    )

    assert isinstance(result, Success)
    assert result.unwrap().reasoning_continuity == continuity


@pytest.mark.asyncio
async def test_an_accepted_completion_keeps_the_calls_before_it() -> None:
    earlier = (
        ProviderAttempt(
            code=ProviderErrorCode.EMPTY_COMPLETION,
            usage=UsageMetrics(input_tokens=10, output_tokens=5, total_tokens=15),
        ),
    )
    completion = ModelCompletion(
        content="Returning one.",
        usage=UsageMetrics(input_tokens=10, output_tokens=5, total_tokens=15),
        finish_reason="tool_calls",
        tool_calls=(_TOOL_CALL,),
        prior_attempts=earlier,
    )

    result = await _service([Success(completion)]).complete(
        [{"role": "user", "content": "run one step"}],
        deadline=create_local_deadline(60.0),
    )

    assert isinstance(result, Success)
    assert result.unwrap().prior_attempts == earlier
