"""The usage file keeps one absolute bucket per Context and hour, within bounds."""

from __future__ import annotations

from pathlib import Path

from perdura.abi.plugin.provider import CostBasis, ProviderErrorCode, UsageMetrics
from perdura.infra.telemetry.usage_file import (
    UsageLedger,
    read_lines,
    read_usage_buckets,
)
from perdura.kernel.context.code_run_state import InferenceTurnRecord
from perdura.kernel.execution.usage import ModelPrices
from perdura.primitive.identities import ContextId, MessageId, OperationId

_HOUR = 3600.0
_START = 500 * _HOUR


def _turn(seq: int, at: float, *, cost: float | None = 0.5) -> InferenceTurnRecord:
    return InferenceTurnRecord(
        seq=seq,
        message_id=MessageId(f"message-{seq}"),
        inference_id=OperationId(f"inference-{seq}"),
        turn=0,
        completed_at=at,
        finish_reason="stop",
        usages=(
            UsageMetrics(
                input_tokens=10,
                output_tokens=2,
                total_cost=cost or 0.0,
                cost_basis=CostBasis.NONE if cost is None else CostBasis.PRICE_TABLE,
            ),
        ),
    )


def _ledger(path: Path, *, max_buckets: int = 100) -> UsageLedger:
    return UsageLedger(path, max_buckets=max_buckets, started_at=_START)


def test_a_bucket_is_the_hour_total_and_a_restart_does_not_count_twice(
    tmp_path: Path,
) -> None:
    path = tmp_path / "usage.jsonl"
    context = ContextId("context-a")
    turns = [_turn(0, _START + 10)]
    ledger = _ledger(path)
    ledger.visit(context, turns, ModelPrices())
    ledger.flush()
    turns.append(_turn(1, _START + 20, cost=None))
    ledger.visit(context, turns, ModelPrices())
    # Not written yet, and already part of what a reader is told.
    pending = ledger.latest()[context, int(_START)]
    assert (pending.model_calls, pending.input_tokens, pending.unpriced_calls) == (
        2,
        20,
        1,
    )
    ledger.flush()

    restarted = _ledger(path)
    restarted.visit(context, turns, ModelPrices())
    restarted.flush()

    assert read_usage_buckets(path) == {(context, int(_START)): pending}
    assert len(read_lines(path)) == 2


def test_the_pair_stays_within_its_bound_and_drops_the_oldest_hours(
    tmp_path: Path,
) -> None:
    path = tmp_path / "usage.jsonl"
    context = ContextId("context-a")
    ledger = _ledger(path, max_buckets=4)
    turns: list[InferenceTurnRecord] = []
    for hour in range(20):
        turns.append(_turn(hour, _START + hour * _HOUR + 1))
        ledger.visit(context, turns, ModelPrices())
        ledger.flush()

    assert len(read_lines(path)) <= 8
    kept = sorted(hour for _, hour in read_usage_buckets(path))
    assert kept[-4:] == [int(_START + hour * _HOUR) for hour in range(16, 20)]


def test_a_bucket_counts_the_calls_that_failed_and_says_why(tmp_path: Path) -> None:
    path = tmp_path / "usage.jsonl"
    context = ContextId("context-a")
    answered = _turn(0, _START + 10)
    retried = answered.model_copy(
        update={
            "usages": (
                UsageMetrics(input_tokens=40, output_tokens=1),
                None,
                *answered.usages,
            ),
            "failure_codes": (
                ProviderErrorCode.TRANSPORT_FAILED,
                ProviderErrorCode.TIMEOUT,
            ),
        }
    )
    ledger = _ledger(path)
    ledger.visit(context, [retried], ModelPrices())
    ledger.flush()

    bucket = read_usage_buckets(path)[context, int(_START)]

    assert (bucket.model_calls, bucket.input_tokens) == (3, 50)
    assert (bucket.unmeasured_calls, bucket.unpriced_calls) == (1, 2)
    assert bucket.failed_calls is not None
    assert (bucket.failed_calls.call_count, bucket.failed_calls.input_tokens) == (2, 40)
    assert {row.reason for row in bucket.failed_calls.by_reason} == {
        ProviderErrorCode.TRANSPORT_FAILED,
        ProviderErrorCode.TIMEOUT,
    }


def test_a_turn_recorded_without_reasons_states_its_failed_calls_as_unknown(
    tmp_path: Path,
) -> None:
    path = tmp_path / "usage.jsonl"
    context = ContextId("context-a")
    answered = _turn(0, _START + 10)
    retried = answered.model_copy(update={"usages": (None, *answered.usages)})
    refused = _turn(1, _START + 20).model_copy(
        update={"usages": (None, None), "finish_reason": "error"}
    )
    ledger = _ledger(path)
    ledger.visit(context, [retried, refused], ModelPrices())
    ledger.flush()

    failed = read_usage_buckets(path)[context, int(_START)].failed_calls

    assert failed is not None
    assert [(row.reason, row.call_count) for row in failed.by_reason] == [(None, 3)]
