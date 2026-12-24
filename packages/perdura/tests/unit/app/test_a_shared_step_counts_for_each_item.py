"""A Step that served several Work items counts in full toward each of them.

The Context still counts that Step once, and Steps with no item stay apart.
"""

from __future__ import annotations

from math import inf

import pytest
from perdura.abi.plugin.provider import CostBasis, UsageMetrics
from perdura.app.context_receipt_period import ReceiptMeasures
from perdura.app.receipt_buckets import BUCKET_SECONDS, ReceiptBuckets
from perdura.app.receipt_code_run_facts import ReceiptCharge, ReceiptCodeRunFact
from perdura.kernel.execution.usage import ModelCall, ModelPrices
from perdura.primitive.identities import InferenceAddress, WorkItemId

FIRST = WorkItemId("work-first")
SECOND = WorkItemId("work-second")
# Start inside a bucket so the Steps cross bucket boundaries.
ORIGIN = 10 * BUCKET_SECONDS + 600.0
PRICES = ModelPrices()


def _step(
    seq: int,
    scope: tuple[WorkItemId, ...],
    start: float,
    end: float,
    *,
    tokens: int,
    cost: float,
) -> ReceiptCodeRunFact:
    return ReceiptCodeRunFact(
        code_run_id=f"step-{seq}",
        number=seq,
        inference_id=InferenceAddress("run-1"),
        work_item_ids=scope,
        started_at=ORIGIN + start,
        terminal_at=ORIGIN + end,
        active_until=ORIGIN + end,
        measured_seconds=end - start,
        charges=(
            ReceiptCharge(
                terminal_at=ORIGIN + end,
                calls=(
                    ModelCall(
                        model_id="scripted-model",
                        usage=UsageMetrics(
                            input_tokens=tokens,
                            output_tokens=tokens // 10,
                            total_cost=cost,
                            cost_basis=CostBasis.PRICE_TABLE,
                        ),
                    ),
                ),
            ),
        ),
    )


# A setup Step, two Steps under the first item, and a last Step that served
# both: it created the second item and completed both.
STEPS = (
    _step(0, (), 0, 100, tokens=1000, cost=0.01),
    _step(1, (FIRST,), 200, 500, tokens=2000, cost=0.02),
    _step(2, (FIRST,), 600, 900, tokens=3000, cost=0.03),
    _step(3, (FIRST, SECOND), 1000, 1200, tokens=4000, cost=0.04),
)


def _all_at_once() -> ReceiptBuckets:
    return ReceiptBuckets.from_rows(ReceiptBuckets().adding(STEPS))


def _one_by_one() -> ReceiptBuckets:
    kept = ReceiptBuckets()
    for step in STEPS:
        kept = kept.with_rows(kept.adding((step,)))
    return kept


def _measures(
    buckets: ReceiptBuckets, scope: tuple[WorkItemId, ...] | None
) -> ReceiptMeasures:
    return ReceiptMeasures(buckets, scope, (), ())


def _figures(
    buckets: ReceiptBuckets,
    scope: tuple[WorkItemId, ...] | None,
    since: float = -inf,
    until: float = inf,
) -> tuple[int, float, float, int | None, float | None]:
    measures = _measures(buckets, scope)
    spend = measures.spend(PRICES, since, until)
    return (
        measures.code_run_count(since, until),
        measures.seconds(since, min(until, ORIGIN + 10_000)),
        measures.elapsed(since, until),
        spend.usage.input_tokens,
        spend.total_cost,
    )


@pytest.mark.parametrize("build", [_all_at_once, _one_by_one])
def test_each_item_counts_the_step_it_shared(build) -> None:
    buckets = build()

    steps, active, elapsed, tokens, cost = _figures(buckets, (SECOND,))
    assert (steps, tokens) == (1, 4000)
    assert active == pytest.approx(200)
    assert elapsed == pytest.approx(200)
    assert cost == pytest.approx(0.04)

    steps, active, elapsed, tokens, cost = _figures(buckets, (FIRST,))
    assert (steps, tokens) == (3, 9000)
    assert active == pytest.approx(800)
    # Its own Steps and the gaps between Steps it served on both sides.
    assert elapsed == pytest.approx(1000)
    assert cost == pytest.approx(0.09)


@pytest.mark.parametrize("build", [_all_at_once, _one_by_one])
def test_the_context_counts_a_shared_step_once(build) -> None:
    buckets = build()

    steps, active, elapsed, tokens, cost = _figures(buckets, None)
    assert (steps, tokens) == (4, 10_000)
    assert active == pytest.approx(900)
    # Time any item held, counted once although two items held the last Step.
    assert elapsed == pytest.approx(1000)
    assert cost == pytest.approx(0.10)

    # Only the Step that served no item is outside every item.
    steps, active, _, tokens, cost = _figures(buckets, ())
    assert (steps, tokens) == (1, 1000)
    assert active == pytest.approx(100)
    assert cost == pytest.approx(0.01)


def test_a_range_reads_the_shared_step_for_each_item() -> None:
    buckets = _all_at_once()
    since, until = ORIGIN + 950, ORIGIN + 1300
    for scope in ((FIRST,), (SECOND,)):
        steps, active, _, tokens, cost = _figures(buckets, scope, since, until)
        assert (steps, tokens) == (1, 4000)
        assert active == pytest.approx(200)
        assert cost == pytest.approx(0.04)
    assert _figures(buckets, None, since, until)[0] == 1


def test_kept_totals_equal_a_rebuild_from_history() -> None:
    assert _one_by_one().rows == _all_at_once().rows


def test_a_range_without_usage_has_an_unknown_cost() -> None:
    buckets = _all_at_once()
    spend = _measures(buckets, (SECOND,)).spend(PRICES, ORIGIN, ORIGIN + 900)
    assert spend.total_cost is None
    assert spend.cost_basis is CostBasis.NONE
