"""Local cost estimation from configured model prices.

Providers billed per call report what they were charged. Subscription providers
charge nothing per call, so the only cost attributable to one of their
inferences is what the same tokens would have cost at the prices the owner
configured. That figure is an estimate and says so. Providers record estimates
when they can. Read projections use the same arithmetic for unpriced usage.
"""

from __future__ import annotations

from perdura.abi.plugin.provider import CostBasis, ProviderModelMetadata, UsageMetrics

_TOKENS_PER_PRICE_UNIT = 1_000_000


def estimate_usage_cost(
    usage: UsageMetrics,
    model: ProviderModelMetadata,
) -> UsageMetrics:
    """Return the usage with an estimated cost, or unchanged when unpriced.

    A model with no configured prices yields no estimate: reporting zero would
    be indistinguishable from a call that genuinely cost nothing.
    """
    if usage.cost_basis is not CostBasis.NONE:
        return usage
    if model.input_price_per_1m <= 0.0 and model.output_price_per_1m <= 0.0:
        return usage
    uncached_input_tokens = usage.uncached_input_tokens
    cached_input_tokens = usage.cached_input_tokens
    output_tokens = usage.output_tokens
    if (
        uncached_input_tokens is None
        or cached_input_tokens is None
        or output_tokens is None
    ):
        # A count this adapter did not collect is unknown, not zero; estimating
        # against a partial usage total would silently understate the cost
        # rather than say so, the same fabrication this function's docstring
        # already refuses for an unpriced model.
        return usage
    cached_price = (
        model.cached_input_price_per_1m
        if model.cached_input_price_per_1m > 0.0
        else model.input_price_per_1m
    )
    cost = (
        uncached_input_tokens * model.input_price_per_1m
        + cached_input_tokens * cached_price
        + output_tokens * model.output_price_per_1m
    ) / _TOKENS_PER_PRICE_UNIT
    if model.provider == "openai-codex" and model.model_name.strip().lower().startswith(
        "gpt-5.6"
    ):
        # Cache writes are already included in the uncached input charge.
        cost += (
            (usage.cache_write_input_tokens or 0)
            * model.input_price_per_1m
            * 0.25
            / _TOKENS_PER_PRICE_UNIT
        )
    return usage.model_copy(
        update={"total_cost": cost, "cost_basis": CostBasis.ESTIMATED}
    )


__all__ = ["estimate_usage_cost"]
