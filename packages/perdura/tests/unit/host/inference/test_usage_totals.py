"""Behavior of summing recorded usage across inferences."""

from __future__ import annotations

from perdura.abi.plugin.provider import CostBasis, UsageMetrics
from perdura.kernel.execution.usage import total_usage


def _usage(*, cost: float, basis: CostBasis) -> UsageMetrics:
    return UsageMetrics(
        input_tokens=100,
        cached_input_tokens=40,
        cache_write_input_tokens=20,
        output_tokens=10,
        total_tokens=110,
        total_cost=cost,
        cost_basis=basis,
    )


def test_no_inferences_total_to_nothing() -> None:
    assert total_usage(()) == UsageMetrics()


def test_tokens_add_up_across_inferences() -> None:
    total = total_usage(
        (
            _usage(cost=1.0, basis=CostBasis.ESTIMATED),
            _usage(cost=2.0, basis=CostBasis.ESTIMATED),
        )
    )

    assert total.input_tokens == 200
    assert total.cached_input_tokens == 80
    assert total.cache_write_input_tokens == 40
    assert total.output_tokens == 20
    assert total.total_tokens == 220


def test_costs_add_up_while_every_inference_shares_a_basis() -> None:
    total = total_usage(
        (
            _usage(cost=1.0, basis=CostBasis.ESTIMATED),
            _usage(cost=2.0, basis=CostBasis.ESTIMATED),
        )
    )

    assert total.total_cost == 3.0
    assert total.cost_basis is CostBasis.ESTIMATED


def test_a_mixed_basis_total_reports_tokens_but_withholds_the_cost() -> None:
    """A billed charge and a local estimate must never read as one number."""
    total = total_usage(
        (
            _usage(cost=1.0, basis=CostBasis.PRICE_TABLE),
            _usage(cost=2.0, basis=CostBasis.ESTIMATED),
        )
    )

    assert total.total_tokens == 220
    assert total.cost_basis is CostBasis.NONE
    assert total.total_cost == 0.0


def test_unpriced_inferences_do_not_erase_a_shared_basis() -> None:
    total = total_usage(
        (
            _usage(cost=1.0, basis=CostBasis.PRICE_TABLE),
            _usage(cost=0.0, basis=CostBasis.NONE),
        )
    )

    assert total.total_cost == 1.0
    assert total.cost_basis is CostBasis.PRICE_TABLE


def test_a_missing_component_is_excluded_from_the_sum_not_read_as_zero() -> None:
    """A record that never reported output_tokens must not silently count as 0
    when summed alongside one that did (USAGE-AUTH-005).
    """
    total = total_usage(
        (
            UsageMetrics(output_tokens=5),
            UsageMetrics(),
        )
    )

    assert total.output_tokens == 5


def test_every_record_missing_a_component_leaves_the_total_none() -> None:
    total = total_usage((UsageMetrics(), UsageMetrics()))

    assert total.output_tokens is None
    assert total.input_tokens is None


def test_usage_scenario_005_two_steps_aggregate_to_distinguishable_task_totals() -> (
    None
):
    """USAGE-SCENARIO-005: one Step reports an explicit 0 output_tokens, one
    Step reports no usage data at all. Each Step's own Task must aggregate to
    a distinguishable total -- 0 for the first, None for the second -- rather
    than both silently reading as 0.
    """
    task_with_explicit_zero_total = total_usage((UsageMetrics(output_tokens=0),))
    task_with_no_usage_total = total_usage((UsageMetrics(),))

    assert task_with_explicit_zero_total.output_tokens == 0
    assert task_with_no_usage_total.output_tokens is None
    assert (
        task_with_explicit_zero_total.output_tokens
        != task_with_no_usage_total.output_tokens
    )
