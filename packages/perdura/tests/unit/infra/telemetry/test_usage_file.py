"""The usage file keeps one absolute bucket per Context and hour, within bounds."""

from __future__ import annotations

from multiprocessing import get_context
from pathlib import Path

from helpers.held_contexts import HeldContext
from helpers.plugin_removal import held_context
from perdura.abi.plugin.provider import CostBasis, ProviderErrorCode, UsageMetrics
from perdura.infra.telemetry.usage_file import (
    OutsideCalls,
    UsageLedger,
    append_outside_calls,
    read_lines,
    read_outside_calls,
    read_usage_buckets,
    rotated_path,
)
from perdura.kernel.context.code_run_state import InferenceTurnRecord
from perdura.kernel.execution.usage import ModelCall, ModelPrices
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


def _context(*turns: InferenceTurnRecord) -> HeldContext:
    context = held_context(ContextId("context-a"))
    for turn in turns:
        _ends(context, turn)
    return context


def _ends(context: HeldContext, turn: InferenceTurnRecord) -> None:
    context.write(lambda tx: tx.put(turn))


def _visit(ledger: UsageLedger, context: HeldContext) -> None:
    gained = context.ask(ledger.gained_since(context.context_id))
    ledger.visit(context.context_id, gained, ModelPrices())


def _ledger(path: Path, *, max_buckets: int = 100) -> UsageLedger:
    return UsageLedger(path, max_buckets=max_buckets, started_at=_START)


def test_a_bucket_is_the_hour_total_and_a_restart_does_not_count_twice(
    tmp_path: Path,
) -> None:
    path = tmp_path / "usage.jsonl"
    context = _context(_turn(0, _START + 10))
    ledger = _ledger(path)
    _visit(ledger, context)
    ledger.flush()
    _ends(context, _turn(1, _START + 20, cost=None))
    _visit(ledger, context)
    # Not written yet, and already part of what a reader is told.
    pending = ledger.latest()[context.context_id, int(_START)]
    assert (pending.model_calls, pending.input_tokens, pending.unpriced_calls) == (
        2,
        20,
        1,
    )
    ledger.flush()

    restarted = _ledger(path)
    _visit(restarted, context)
    restarted.flush()

    assert read_usage_buckets(path) == {(context.context_id, int(_START)): pending}
    assert len(read_lines(path)) == 2


def test_the_pair_stays_within_its_bound_and_drops_the_oldest_hours(
    tmp_path: Path,
) -> None:
    path = tmp_path / "usage.jsonl"
    context = _context()
    ledger = _ledger(path, max_buckets=4)
    for hour in range(20):
        _ends(context, _turn(hour, _START + hour * _HOUR + 1))
        _visit(ledger, context)
        ledger.flush()

    assert len(read_lines(path)) <= 8
    kept = sorted(hour for _, hour in read_usage_buckets(path))
    assert kept[-4:] == [int(_START + hour * _HOUR) for hour in range(16, 20)]


def test_a_bucket_counts_the_calls_that_failed_and_says_why(tmp_path: Path) -> None:
    path = tmp_path / "usage.jsonl"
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
    context = _context(retried)
    ledger = _ledger(path)
    _visit(ledger, context)
    ledger.flush()

    bucket = read_usage_buckets(path)[context.context_id, int(_START)]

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
    answered = _turn(0, _START + 10)
    retried = answered.model_copy(update={"usages": (None, *answered.usages)})
    refused = _turn(1, _START + 20).model_copy(
        update={"usages": (None, None), "finish_reason": "error"}
    )
    context = _context(retried, refused)
    ledger = _ledger(path)
    _visit(ledger, context)
    ledger.flush()

    failed = read_usage_buckets(path)[context.context_id, int(_START)].failed_calls

    assert failed is not None
    assert [(row.reason, row.call_count) for row in failed.by_reason] == [(None, 3)]


def test_an_hour_that_gains_one_more_turn_keeps_all_it_had(tmp_path: Path) -> None:
    """More turns than one page reads, in the hour before and in this one."""

    path = tmp_path / "usage.jsonl"
    context = _context(*(_turn(seq, _START + seq) for seq in range(250)))
    for seq in range(250, 500):
        _ends(context, _turn(seq, _START + _HOUR + seq - 250))
    ledger = _ledger(path)
    _visit(ledger, context)
    _ends(context, _turn(500, _START + _HOUR + 300))
    _visit(ledger, context)
    _visit(ledger, context)

    calls = {hour: bucket.model_calls for (_, hour), bucket in ledger.latest().items()}

    assert calls == {int(_START): 250, int(_START + _HOUR): 251}


def test_an_older_answer_does_not_take_back_a_counted_turn(tmp_path: Path) -> None:
    context = _context(_turn(0, _START + 10))
    ledger = _ledger(tmp_path / "usage.jsonl")
    older = context.ask(ledger.gained_since(context.context_id))
    _ends(context, _turn(1, _START + 20))
    _visit(ledger, context)

    ledger.visit(context.context_id, older, ModelPrices())

    assert ledger.latest()[context.context_id, int(_START)].model_calls == 2


def test_the_calls_of_a_model_test_outlive_the_hours_beside_them(
    tmp_path: Path,
) -> None:
    path = tmp_path / "usage.jsonl"
    context = _context()
    ledger = _ledger(path, max_buckets=2)
    made: list[OutsideCalls] = []
    for hour in range(12):
        at = _START + hour * _HOUR + 1
        _ends(context, _turn(hour, at))
        _visit(ledger, context)
        ledger.flush()
        # Another process can write this one: the ledger is never told of it.
        made.append(
            OutsideCalls(at=at, calls=(ModelCall(model_id="model-a", failed=True),))
        )
        append_outside_calls(path, made[-1])

    assert read_outside_calls(path) == tuple(made)
    assert int(_START) not in {hour for _, hour in read_usage_buckets(path)}


def _write_calls(path: Path) -> None:
    for number in range(400):
        call = ModelCall(model_id="model-a", failed=True)
        append_outside_calls(path, OutsideCalls(at=number, calls=(call,)))


def test_calls_another_process_writes_during_compaction_are_kept(
    tmp_path: Path,
) -> None:
    path = tmp_path / "usage.jsonl"
    context = _context()
    # One bucket fills the file, so every flush compacts it.
    ledger = _ledger(path, max_buckets=1)
    turns = 0
    other = get_context("spawn").Process(target=_write_calls, args=(path,))
    other.start()
    while other.is_alive():
        _ends(context, _turn(turns, _START + 1))
        turns += 1
        _visit(ledger, context)
        ledger.flush()
    other.join()
    assert other.exitcode == 0

    assert sorted(made.at for made in read_outside_calls(path)) == list(range(400))
    bucket = read_usage_buckets(path)[context.context_id, int(_START)]
    assert bucket.model_calls == turns > 1


def test_a_stop_during_compaction_counts_no_call_twice(tmp_path: Path) -> None:
    path = tmp_path / "usage.jsonl"
    made = OutsideCalls(at=1.0, calls=(ModelCall(model_id="model-a", failed=True),))
    append_outside_calls(path, made)
    rotated_path(path).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")

    assert read_outside_calls(path) == (made,)
