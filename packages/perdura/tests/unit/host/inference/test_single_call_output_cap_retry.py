from __future__ import annotations

import pytest
from helpers.config_service import build_test_runtime_config
from helpers.mock_provider import ScriptedLLMService
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ModelToolCall,
    ProviderAttempt,
    ProviderCapability,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    UsageMetrics,
    WireProtocol,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.reliability import SingleCallInferenceService
from perdura.infra.runtime.inference.retry import RetryWrappedLLMService
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.operation.deadline import create_local_deadline
from returns.result import Failure, Success


def _no_provider_capability(provider_name: str) -> ProviderCapability | None:
    """No provider declares a capability for these reliability scenarios."""

    del provider_name
    return None


def _config() -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="m",
        models={
            "m": ModelConfig(
                model_name="gpt-test",
                provider="openai",
                stream=True,
            )
        },
    )


def _response_error(details: str) -> ProviderError:
    return ProviderError(
        category=ProviderErrorCategory.RESPONSE,
        code=ProviderErrorCode.INVALID_RESPONSE,
        summary="Provider rejected the output budget",
        location="test_single_call_output_cap_retry.fake_provider.complete",
        context={"details": details},
    )


def _short_timeout_config() -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="m",
        models={
            "m": ModelConfig(
                model_name="gpt-test",
                provider="openai",
                stream=True,
            )
        },
    )


def _short_timeout_with_slow_retry_config() -> ExperimentConfig:
    config = _short_timeout_config()
    return config.model_copy(
        update={
            "retry": config.retry.model_copy(
                update={
                    "max_attempts": 2,
                    "wait_min": 1.1,
                    "wait_max": 1.1,
                }
            )
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_value_1",),
    [
        pytest.param(
            "tool_calls", id="single_call_reliability_preserves_native_tool_calls"
        ),
        pytest.param(
            "stop", id="single_call_reliability_preserves_a_tool_call_reported_as_stop"
        ),
    ],
)
async def test_single_call_reliability_preserves_native_tool_calls(
    case_value_1: str,
) -> None:
    tool_call = ModelToolCall(
        call_id="call-1", name="execute_python", arguments={"code": "await suspend()"}
    )
    service_under_test = ScriptedLLMService(
        [
            Success(
                ModelCompletion(
                    content="",
                    usage=UsageMetrics(output_tokens=5, total_tokens=10),
                    finish_reason=case_value_1,
                    tool_calls=(tool_call,),
                )
            )
        ]
    )
    service = SingleCallInferenceService(
        config=_config(),
        model_name="m",
        llm_service=service_under_test,
        provider_capability_resolver=_no_provider_capability,
    )
    result = await service.complete(
        [{"role": "user", "content": "run one step"}],
        deadline=create_local_deadline(60.0),
    )
    assert result == Success(
        ModelCompletion(
            content="",
            usage=UsageMetrics(output_tokens=5, total_tokens=10),
            finish_reason=case_value_1,
            tool_calls=(tool_call,),
        )
    )


@pytest.mark.asyncio
async def test_single_call_output_cap_retry_applies_once_with_safety_margin() -> None:
    service_under_test = ScriptedLLMService(
        [
            Failure(
                _response_error(
                    "max_tokens: 32768 > context_window: 200000 - input_tokens: "
                    "190000 = available_tokens: 10000"
                )
            ),
            Success(
                ModelCompletion(
                    content="ok",
                    usage=UsageMetrics(output_tokens=5, total_tokens=10),
                    finish_reason="stop",
                )
            ),
        ]
    )
    service = SingleCallInferenceService(
        config=_config(),
        model_name="m",
        llm_service=service_under_test,
        provider_capability_resolver=_no_provider_capability,
    )

    result = await service.complete(
        [{"role": "user", "content": "short prompt"}],
        deadline=create_local_deadline(60.0),
    )

    # The rejected first call was billed, so it rides on the outcome.
    assert result == Success(
        ModelCompletion(
            content="ok",
            usage=UsageMetrics(output_tokens=5, total_tokens=10),
            finish_reason="stop",
            prior_attempts=(
                ProviderAttempt(
                    code=ProviderErrorCode.INVALID_RESPONSE,
                    cause=ProviderErrorCode.INVALID_RESPONSE.value,
                ),
            ),
        )
    )
    service_under_test.request_kwargs[0]
    second_kwargs = service_under_test.request_kwargs[1]
    assert second_kwargs["max_output_tokens"] == 9936
    assert second_kwargs["max_tokens"] == 9936


@pytest.mark.asyncio
async def test_single_call_output_cap_retry_only_once() -> None:
    first_error = _response_error(
        "max_tokens: 32768 > context_window: 200000 - input_tokens: 190000 = "
        "available_tokens: 20000"
    )
    second_error = _response_error(
        "max_tokens: 128000 > context_window: 200000 - input_tokens: 188000 = "
        "available_tokens: 12000"
    )
    service_under_test = ScriptedLLMService(
        [
            Failure(first_error),
            Failure(second_error),
        ]
    )
    service = SingleCallInferenceService(
        config=_config(),
        model_name="m",
        llm_service=service_under_test,
        provider_capability_resolver=_no_provider_capability,
    )

    result = await service.complete(
        [{"role": "user", "content": "short prompt"}],
        deadline=create_local_deadline(60.0),
    )

    assert result.failure() == second_error.model_copy(
        update={"prior_attempts": first_error.calls()}
    )


@pytest.mark.asyncio
async def test_single_call_output_cap_retry_skips_prompt_too_long() -> None:
    service_under_test = ScriptedLLMService(
        [Failure(_response_error("prompt is too long: 205000 tokens > 200000 maximum"))]
    )
    service = SingleCallInferenceService(
        config=_config(),
        model_name="m",
        llm_service=service_under_test,
        provider_capability_resolver=_no_provider_capability,
    )

    result = await service.complete(
        [{"role": "user", "content": "short prompt"}],
        deadline=create_local_deadline(60.0),
    )

    assert result.failure().code is ProviderErrorCode.INVALID_RESPONSE
    assert result.failure().context["failure_kind"] == "prompt_too_long"


@pytest.mark.asyncio
async def test_single_call_normalizes_a_provider_stop_reason() -> None:
    completion = ModelCompletion(
        content="Done.", usage=UsageMetrics(), finish_reason="end_turn"
    )
    service = SingleCallInferenceService(
        config=_config(),
        model_name="m",
        llm_service=ScriptedLLMService([Success(completion)]),
        provider_capability_resolver=_no_provider_capability,
    )

    result = await service.complete(
        [{"role": "user", "content": "short prompt"}],
        deadline=create_local_deadline(60.0),
    )

    assert result.unwrap().finish_reason == "stop"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_base", "capability", "url"),
    [
        (
            "https://api.openai.com/v1/",
            None,
            "https://api.openai.com/v1/chat/completions",
        ),
        (
            "https://chatgpt.com/backend-api/codex/",
            ProviderCapability(
                provider_name="openai", wire_protocol=WireProtocol.OPENAI_RESPONSES
            ),
            "https://chatgpt.com/backend-api/codex/responses",
        ),
    ],
)
async def test_a_refusal_nothing_retries_names_the_request_url(
    api_base: str, capability: ProviderCapability | None, url: str
) -> None:
    config = _config()
    config = config.model_copy(
        update={
            "models": {
                "m": config.models["m"].model_copy(update={"api_base": api_base})
            }
        }
    )
    service = SingleCallInferenceService(
        config=config,
        model_name="m",
        llm_service=ScriptedLLMService([Failure(_response_error("refused"))]),
        provider_capability_resolver=lambda _name: capability,
    )

    result = await service.complete(
        [{"role": "user", "content": "short prompt"}],
        deadline=create_local_deadline(60.0),
    )

    assert result.failure().summary.endswith(f"request={url}")


@pytest.mark.asyncio
async def test_single_call_service_preserves_typed_retry_exhaustion() -> None:
    outage = ProviderError(
        category=ProviderErrorCategory.TRANSPORT,
        code=ProviderErrorCode.TIMEOUT,
        summary="Provider retry budget exhausted",
        location="RetryWrappedLLMService.complete",
        context={"retry_exhausted": True, "retry_attempts": 3},
    )
    service_under_test = ScriptedLLMService([Failure(outage)])
    service = SingleCallInferenceService(
        config=_config(),
        model_name="m",
        llm_service=service_under_test,
        provider_capability_resolver=_no_provider_capability,
    )

    result = await service.complete(
        [{"role": "user", "content": "short prompt"}],
        deadline=create_local_deadline(60.0),
    )

    assert result.failure() is outage


@pytest.mark.asyncio
async def test_single_call_service_shares_deadline_with_retry_chain() -> None:
    config = _short_timeout_with_slow_retry_config()
    service_under_test = ScriptedLLMService(
        [
            Failure(
                ProviderError(
                    category=ProviderErrorCategory.TRANSPORT,
                    code=ProviderErrorCode.TIMEOUT,
                    summary="temporary timeout",
                    location="test_single_call_output_cap_retry.provider",
                ),
            ),
            Failure(
                ProviderError(
                    category=ProviderErrorCategory.TRANSPORT,
                    code=ProviderErrorCode.TIMEOUT,
                    summary="temporary timeout",
                    location="test_single_call_output_cap_retry.provider",
                )
            ),
        ]
    )
    service = SingleCallInferenceService(
        config=config,
        model_name="m",
        llm_service=RetryWrappedLLMService(
            service_under_test,
            config.retry,
        ),
        provider_capability_resolver=_no_provider_capability,
    )

    result = await service.complete(
        [{"role": "user", "content": "short prompt"}],
        deadline=create_local_deadline(1.0),
    )

    failure = result.failure()
    assert failure.code is ProviderErrorCode.TIMEOUT
    assert failure.context["retry_exhausted"] is True
    assert failure.context["retry_attempts"] == 1
