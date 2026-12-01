"""Behavior of local cost estimation for subscription providers."""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.plugin.provider import CostBasis, ProviderModelConfig, UsageMetrics
from perdura.abi.plugin.provider_pricing import estimate_usage_cost


def _model(
    *,
    input_price: float = 0.0,
    output_price: float = 0.0,
    cached_price: float = 0.0,
) -> ProviderModelConfig:
    return ProviderModelConfig(
        model_name="model-under-test",
        provider="subscription",
        input_price_per_1m=input_price,
        output_price_per_1m=output_price,
        cached_input_price_per_1m=cached_price,
    )


def test_an_unpriced_model_reports_no_cost_rather_than_zero() -> None:
    usage = UsageMetrics(input_tokens=1_000, output_tokens=500, total_tokens=1_500)

    estimated = estimate_usage_cost(usage, _model())

    assert estimated.cost_basis is CostBasis.NONE
    assert estimated.total_cost == 0.0


def test_cost_is_the_configured_price_of_the_tokens_consumed() -> None:
    usage = UsageMetrics(
        input_tokens=1_000_000,
        cached_input_tokens=0,
        output_tokens=1_000_000,
        total_tokens=2_000_000,
    )

    estimated = estimate_usage_cost(usage, _model(input_price=3.0, output_price=15.0))

    assert estimated.total_cost == 18.0
    assert estimated.cost_basis is CostBasis.ESTIMATED


def test_cached_input_is_billed_at_the_cached_price() -> None:
    usage = UsageMetrics(
        input_tokens=1_000_000,
        cached_input_tokens=1_000_000,
        output_tokens=0,
        total_tokens=1_000_000,
    )

    estimated = estimate_usage_cost(
        usage, _model(input_price=3.0, output_price=15.0, cached_price=0.3)
    )

    assert estimated.total_cost == 0.3


def test_cached_input_falls_back_to_the_uncached_price_when_unconfigured() -> None:
    usage = UsageMetrics(
        input_tokens=1_000_000,
        cached_input_tokens=1_000_000,
        output_tokens=0,
        total_tokens=1_000_000,
    )

    estimated = estimate_usage_cost(usage, _model(input_price=3.0))

    assert estimated.total_cost == 3.0


def test_a_provider_reported_cost_is_never_overwritten() -> None:
    billed = UsageMetrics(
        input_tokens=1_000_000,
        output_tokens=0,
        total_tokens=1_000_000,
        total_cost=99.0,
        cost_basis=CostBasis.PRICE_TABLE,
    )

    assert estimate_usage_cost(billed, _model(input_price=3.0)) == billed


@given(
    uncached=st.integers(min_value=0, max_value=10_000_000),
    cached=st.integers(min_value=0, max_value=10_000_000),
    output=st.integers(min_value=0, max_value=10_000_000),
    input_price=st.floats(min_value=0.01, max_value=1_000.0),
    output_price=st.floats(min_value=0.0, max_value=1_000.0),
    cached_price=st.floats(min_value=0.01, max_value=1_000.0),
)
def test_a_cache_hit_never_costs_more_than_the_same_tokens_uncached(
    uncached: int,
    cached: int,
    output: int,
    input_price: float,
    output_price: float,
    cached_price: float,
) -> None:
    """Cached input is discounted, so caching can only ever lower the bill."""
    discounted_price = min(cached_price, input_price)
    usage = UsageMetrics(
        input_tokens=uncached + cached,
        cached_input_tokens=cached,
        output_tokens=output,
        total_tokens=uncached + cached + output,
    )
    all_uncached = UsageMetrics(
        input_tokens=uncached + cached,
        cached_input_tokens=0,
        output_tokens=output,
        total_tokens=uncached + cached + output,
    )
    model = ProviderModelConfig(
        model_name="model-under-test",
        provider="subscription",
        input_price_per_1m=input_price,
        output_price_per_1m=output_price,
        cached_input_price_per_1m=discounted_price,
    )

    with_cache = estimate_usage_cost(usage, model).total_cost
    without_cache = estimate_usage_cost(all_uncached, model).total_cost

    assert with_cache <= without_cache + 1e-9
