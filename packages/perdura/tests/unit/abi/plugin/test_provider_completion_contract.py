from __future__ import annotations

import pytest
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    UsageMetrics,
)
from pydantic import ValidationError


def test_completion_and_error_are_frozen_strict_boundary_models() -> None:
    completion = ModelCompletion(
        content="complete output",
        usage=UsageMetrics(),
        finish_reason="stop",
    )
    for field_name in ("delta", "callback", "on_token"):
        with pytest.raises(ValidationError):
            ModelCompletion.model_validate(
                {
                    **completion.model_dump(),
                    field_name: "forbidden public streaming state",
                }
            )
    with pytest.raises(ValidationError):
        ProviderError.model_validate(
            {
                "category": ProviderErrorCategory.RESPONSE,
                "code": ProviderErrorCode.INVALID_RESPONSE,
                "summary": "invalid response",
                "location": "provider.complete",
                "context": {},
                "exception": "forbidden untyped error",
            }
        )
    empty = ModelCompletion(content="", usage=UsageMetrics(), finish_reason="stop")
    assert empty.content == ""
    assert empty.tool_calls == ()


def test_usage_metrics_keeps_cache_writes_as_a_subset_of_uncached_input() -> None:
    usage = UsageMetrics(
        input_tokens=100,
        cached_input_tokens=40,
        cache_write_input_tokens=60,
    )

    assert usage.uncached_input_tokens == 60
    assert usage.cache_write_input_tokens == 60


def test_usage_metrics_model_rejects_cache_writes_beyond_uncached_input() -> None:
    """The model's own validator refuses it, whatever built the values.

    `tests/unit/host/inference/test_usage_metrics.py` asserts the same
    invariant one layer out, where a Provider's raw usage payload is
    normalized; this one holds even for a caller that constructs the model
    directly.
    """

    with pytest.raises(ValidationError, match="cache_write_input_tokens"):
        UsageMetrics(
            input_tokens=100,
            cached_input_tokens=80,
            cache_write_input_tokens=30,
        )
