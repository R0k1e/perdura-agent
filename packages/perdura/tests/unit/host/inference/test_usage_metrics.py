"""Usage accounting returned by the public model completion boundary."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from perdura.abi.plugin.provider import (
    CostBasis,
    ProviderInferenceConfig,
    ProviderModelConfig,
    UsageMetrics,
)
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.service import LiteLLMService
from returns.primitives.exceptions import UnwrapFailedError
from returns.result import Failure


def _complete_usage(*, raw_usage: object, model: str, cost: float) -> UsageMetrics:
    service = LiteLLMService(
        ProviderInferenceConfig(
            default_model_id=model,
            seed=0,
            models={
                model: ProviderModelConfig(
                    model_name=model,
                    provider="openai",
                    stream=False,
                )
            },
        ),
        model,
    )

    async def respond(**kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="ok", tool_calls=None),
                    finish_reason="stop",
                )
            ],
            usage=raw_usage,
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("litellm.acompletion", respond)
        patch.setattr("litellm.completion_cost", lambda **kwargs: cost)

        async def complete():
            return await service.complete(
                [{"role": "user", "content": "hello"}],
                deadline=create_local_deadline(60),
                stream_idle_timeout_seconds=60,
                model_name=model,
            )

        result = asyncio.run(complete())
    return result.unwrap().usage


def test_usage_metrics_prefers_raw_fields_and_cached_tokens() -> None:
    usage = _complete_usage(
        raw_usage={
            "input_tokens": 18,
            "output_tokens": 7,
            "total_tokens": 28,
            "input_tokens_details": {
                "cached_tokens": 4,
                "cache_write_tokens": 6,
            },
            "prompt_tokens_details": {"cached_tokens": 2},
        },
        model="gpt-test",
        cost=1.23,
    )

    assert usage == UsageMetrics(
        input_tokens=18,
        cached_input_tokens=4,
        cache_write_input_tokens=6,
        output_tokens=7,
        total_tokens=28,
        total_cost=1.23,
        cost_basis=CostBasis.PRICE_TABLE,
    )


def test_usage_scenario_001_no_usage_block_at_all_leaves_every_token_field_none() -> (
    None
):
    """USAGE-SCENARIO-001: a litellm response with no usage block at all.

    Every token field must come back None through the real adapter, never a
    coerced 0 -- a missing count is not the same fact as a reported zero.
    """
    usage = _complete_usage(raw_usage=None, model="gpt-test", cost=0.0)

    assert usage.input_tokens is None
    assert usage.cached_input_tokens is None
    assert usage.cache_write_input_tokens is None
    assert usage.output_tokens is None
    assert usage.total_tokens is None
    assert usage.reasoning_tokens is None


def test_usage_scenario_002_explicit_zero_output_tokens_stays_the_integer_zero() -> (
    None
):
    """USAGE-SCENARIO-002: a provider reporting output_tokens: 0 explicitly.

    That must produce the integer 0, distinguishable from
    USAGE-SCENARIO-001's None for a field the provider never sent at all.
    """
    usage = _complete_usage(
        raw_usage={"output_tokens": 0},
        model="gpt-test",
        cost=0.0,
    )

    assert usage.output_tokens == 0
    assert usage.output_tokens is not None
    # Every other field genuinely was not reported alongside it.
    assert usage.input_tokens is None
    assert usage.total_tokens is None


def test_usage_metrics_total_tokens_stays_none_when_the_provider_omits_it() -> None:
    """A missing `total_tokens` is never synthesized from input + output.

    USAGE-AUTH-002.
    """
    usage = _complete_usage(
        raw_usage={"input_tokens": 12, "output_tokens": 5},
        model="gpt-test",
        cost=0.0,
    )

    assert usage.input_tokens == 12
    assert usage.output_tokens == 5
    assert usage.total_tokens is None


def test_usage_metrics_skips_a_negative_or_non_numeric_field_rather_than_estimating() -> (
    None
):
    """A garbage or negative reported value is treated as not reported.

    No token-estimation helper is ever invoked to fill the gap (USAGE-AUTH-002).
    """
    usage = _complete_usage(
        raw_usage={
            "input_tokens": "19",
            "output_tokens": -1,
            "input_tokens_details": {"cached_tokens": -2},
            "total_tokens": "not-a-number",
        },
        model="gpt-test",
        cost=0.0,
    )

    assert usage.input_tokens == 19
    assert usage.output_tokens is None
    assert usage.cached_input_tokens is None
    assert usage.total_tokens is None


def test_usage_metrics_rejects_cache_writes_beyond_uncached_input() -> None:
    allowed = _complete_usage(
        raw_usage={
            "input_tokens": 10,
            "output_tokens": 1,
            "input_tokens_details": {"cached_tokens": 8, "cache_write_tokens": 2},
        },
        model="gpt-test",
        cost=0.0,
    )
    assert allowed.cache_write_input_tokens == 2
    with pytest.raises(UnwrapFailedError) as captured:
        _complete_usage(
            raw_usage={
                "input_tokens": 10,
                "output_tokens": 1,
                "input_tokens_details": {
                    "cached_tokens": 8,
                    "cache_write_tokens": 3,
                },
            },
            model="gpt-test",
            cost=0.0,
        )
    assert isinstance(captured.value.halted_container, Failure)
    assert (
        captured.value.halted_container.failure().context["error_type"] == "ValueError"
    )


@pytest.mark.parametrize(
    ("case_value_1", "case_value_2"),
    [
        pytest.param(
            15,
            "completion_tokens_details",
            id="usage_metrics_reasoning_tokens_from_completion_tokens_details",
        ),
        pytest.param(
            9,
            "output_tokens_details",
            id="usage_metrics_reasoning_tokens_from_output_tokens_details",
        ),
    ],
)
def test_usage_metrics_reasoning_tokens_from_completion_tokens_details(
    case_value_1: int, case_value_2: str
) -> None:
    usage = _complete_usage(
        raw_usage={
            "output_tokens": 40,
            case_value_2: {"reasoning_tokens": case_value_1},
        },
        model="gpt-test",
        cost=0.0,
    )
    assert usage.reasoning_tokens == case_value_1
