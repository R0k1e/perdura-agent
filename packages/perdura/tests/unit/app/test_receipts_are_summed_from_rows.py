"""Receipts sum the answers and CodeRuns a Context's store holds."""

from pathlib import Path

from helpers.context_store import open_context_store
from perdura.abi.plugin.provider import CostBasis, ProviderErrorCode, UsageMetrics
from perdura.app.receipt_sums import ReceiptMeasures, ReceiptSums, work_facts
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    CodeRunRecord,
    InferenceTurnRecord,
)
from perdura.kernel.execution.usage import ModelPrices
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    WorkItemId,
)

REPORT, INDEX = WorkItemId("report"), WorkItemId("index")
_FOREVER = 1e9


def _answer(
    seq: int, begun: float, ended: float, *items: WorkItemId, code: bool = True
) -> InferenceTurnRecord:
    return InferenceTurnRecord(
        seq=seq,
        message_id=MessageId(f"answer-{seq}"),
        inference_id=OperationId("inference"),
        turn=seq,
        requested_at=OccurredAt(begun),
        completed_at=OccurredAt(ended),
        finish_reason="stop",
        code_run_id=CodeRunId(f"code-{seq}") if code else None,
        work_item_ids=() if code else items,
        usages=(
            UsageMetrics(
                input_tokens=10,
                output_tokens=2,
                total_cost=0.5,
                cost_basis=CostBasis.PRICE_TABLE,
            ),
        ),
    )


def _code(
    seq: int, started: float, settled: float | None, *items: WorkItemId
) -> CodeRunRecord:
    return CodeRunRecord.model_validate(
        {
            "seq": seq,
            "code_run_id": f"code-{seq}",
            "origin": "inference",
            "submitted_message_id": f"submitted-{seq}",
            "submitted_at": started,
            "started_at": started,
            "claim_id": f"claim-{seq}",
            "settled_message_id": None if settled is None else f"settled-{seq}",
            "settled_at": settled,
            "inference_id": "inference",
            "turn_message_id": f"answer-{seq}",
            "work_item_ids": items,
        }
    )


async def _sums(tmp_path: Path, *rows: InferenceTurnRecord | CodeRunRecord):
    store = await open_context_store(tmp_path / "context.db", *rows)
    try:
        return ReceiptSums.of(await store.read(work_facts))
    finally:
        await store.log.close()


async def test_shared_work_counts_for_each_item_and_once_for_the_context(
    tmp_path: Path,
) -> None:
    sums = await _sums(
        tmp_path,
        _answer(0, 0, 10),
        _code(0, 10, 20, REPORT, INDEX),
        _answer(1, 50, 60),
        _code(1, 60, 65, REPORT),
        _answer(2, 100, 104, code=False),
    )
    context, report, index, unowned = (
        ReceiptMeasures(sums, group) for group in (None, (REPORT,), (INDEX,), ())
    )

    counts = [
        measures.code_run_count(0, _FOREVER)
        for measures in (context, report, index, unowned)
    ]
    assert counts == [2, 2, 1, 0]
    assert [m.seconds(0, _FOREVER) for m in (context, report, index, unowned)] == [
        39,
        35,
        20,
        4,
    ]
    # The report was held through the pause between its two CodeRuns.
    assert (report.elapsed(0, _FOREVER), index.elapsed(0, _FOREVER)) == (65, 20)
    assert context.elapsed(0, _FOREVER) == 65
    # A range counts what ended or was charged in it, and clips time to it.
    assert (report.code_run_count(20, 65), report.seconds(15, 55)) == (1, 10)
    assert report.spend(ModelPrices(), 0, 60).total_cost == 0.5
    assert context.spend(ModelPrices(), 0, _FOREVER).usage.input_tokens == 30
    assert sums.bounds[REPORT] == ((0, "code-0"), (1, "code-1"))


async def test_code_that_runs_counts_to_the_moment_of_the_question(
    tmp_path: Path,
) -> None:
    sums = await _sums(
        tmp_path,
        _answer(0, 0, 10),
        _code(0, 10, 20, REPORT),
        _answer(1, 30, 40),
        _code(1, 40, None, REPORT),
    )
    report = ReceiptMeasures(sums, (REPORT,))

    assert (report.code_run_count(0, 100), report.seconds(0, 100)) == (1, 90)
    assert report.elapsed(0, 100) == 100
    assert report.usage(0, 100).spend(ModelPrices()).model_calls == 2
    assert report.was_at_work(90, 95, now=100)
    assert not ReceiptMeasures(sums, (INDEX,)).was_at_work(0, 100, now=100)


async def test_a_failed_call_is_in_the_spend_of_its_item(tmp_path: Path) -> None:
    answer = _answer(0, 0, 10)
    retried = answer.model_copy(
        update={
            "usages": (None, *answer.usages),
            "failure_codes": (ProviderErrorCode.TIMEOUT,),
        }
    )
    sums = await _sums(tmp_path, retried, _code(0, 10, 20, REPORT))

    spend = ReceiptMeasures(sums, (REPORT,)).spend(ModelPrices(), 0, _FOREVER)
    assert (spend.model_calls, spend.unmeasured_calls) == (2, 1)
    assert spend.failed.call_count == 1


async def test_code_side_by_side_counts_once_for_an_item_they_share(
    tmp_path: Path,
) -> None:
    sums = await _sums(
        tmp_path,
        _answer(0, 0, 1),
        _answer(1, 0, 1),
        _code(0, 1, 10, REPORT),
        _code(1, 1, 12, REPORT, INDEX),
    )

    assert ReceiptMeasures(sums, (REPORT,)).seconds(0, _FOREVER) == 12


async def test_code_that_ended_replaces_the_figures_of_its_run(tmp_path: Path) -> None:
    sums = await _sums(
        tmp_path,
        _answer(0, 0, 10),
        _code(0, 10, None, REPORT),
        _code(0, 10, 20, REPORT, INDEX),
    )

    assert sums.live == ()
    for group in (None, (REPORT,), (INDEX,)):
        measures = ReceiptMeasures(sums, group)
        assert measures.code_run_count(0, _FOREVER) == 1
        assert measures.seconds(0, _FOREVER) == 20
