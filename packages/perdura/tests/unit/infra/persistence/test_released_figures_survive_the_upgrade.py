"""Every figure v0.1.4 showed of released work is the one shown after the upgrade.

`fixtures/released_figures.json` states, for every captured store, what v0.1.4's
own readers answered about it. None there is a figure v0.1.4 did not know.

- A step is its start, its end, its outcome, its model, the duration of its
  model call and of its code, its input, cached, cache-write and output
  tokens, and its cost.
- A run is its phase, its start, its end, its compute time, the same tokens
  and its cost.
- A store's spend is those tokens and its cost.

No released store states a currency.
"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.histories_on_rows import DiagnosticReads, open_upgraded
from perdura.app.code_run_facts import code_run_fact
from perdura.app.inference_views import inference_list
from perdura.app.receipt_sums import work_facts
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.request_rows import recorded_requests
from perdura.kernel.context.rows import CODE_RUN_ARCHIVE, CODE_RUN_RECORD, INFERENCE
from perdura.kernel.execution.usage import spend_of, turn_duration_ms
from perdura.primitive.identities import OccurredAt

pytestmark = pytest.mark.anyio

FIXTURES = Path(__file__).parents[3] / "fixtures"
EXPECTED = json.loads((FIXTURES / "released_figures.json").read_text())
STORES = sorted(
    {
        str(path.parents[2].relative_to(FIXTURES / "persisted"))
        for path in (FIXTURES / "persisted").glob("**/contexts/*/domain.db")
        # Its Agents were never at work.
        if "released_half_created_1" not in path.parts
    }
)
TOKENS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
)
# A released build left these words for work the upgrade has to end or restate.
ENDED_AS = {
    "waiting": {"succeeded"},
    "running": {"failed", "queued"},
    "pausing": {"paused"},
    "cancelling": {"cancelled"},
}
STEP_ENDED_AS = {None: "interrupted", "completed": "succeeded"}
# Its one queued Run was built by hand, names no admission and did no work.
NOT_ADMITTED = "message_log_generation_1/instance"
# v0.1.4 called its one Step failed and recorded that a restart interrupted it.
FAILED_BY_A_RESTART = "released_command_ends_1/ended_for_a_failed_run/instance"


def _tokens(calls) -> list[int | None]:
    measured = [call.usage for call in calls if call.usage is not None]
    return [
        None
        if all(getattr(usage, name) is None for usage in measured)
        else sum(getattr(usage, name) or 0 for usage in measured)
        for name in TOKENS
    ]


def _figures(rows: ContextRows):
    archived = {item.code_run_id for item in rows.all(CODE_RUN_ARCHIVE)}
    receipts = {fact.code_run_id: fact for fact in work_facts(rows)}
    steps = []
    for record in sorted(rows.all(CODE_RUN_RECORD), key=lambda item: item.seq):
        if record.code_run_id not in archived:
            continue
        fact = code_run_fact(rows, record)
        turn = fact.turn
        calls = [
            call
            for request in recorded_requests(rows)
            if turn is not None and request.completed_at == turn.completed_at
            for call in request.calls
        ]
        steps.append(
            (
                fact.submitted_at,
                fact.settled_at,
                fact.status.value,
                None if turn is None else turn.model_id,
                None if turn is None else turn_duration_ms(turn),
                fact.execution_ms,
                _tokens(calls),
                spend_of(calls).total_cost,
                receipts[str(record.code_run_id)].measured_seconds,
            )
        )
    listed = {
        item.inference_id: item
        for item in inference_list(rows, redact=str, observed_at=OccurredAt(0)).items
    }
    runs = []
    for admission in sorted(rows.all(INFERENCE), key=lambda item: item.admitted_at):
        shown = listed[admission.origin.run_id]
        calls = [
            call
            for request in recorded_requests(rows, shown.inference_id)
            for call in request.calls
        ]
        runs.append((shown, spend_of(calls).total_cost))
    spend = spend_of(
        call for request in recorded_requests(rows) for call in request.calls
    )
    return steps, runs, spend


@pytest.mark.parametrize("store", STORES)
async def test_the_figures_of_released_work_survive_the_upgrade(
    store: str, tmp_path: Path
) -> None:
    upgraded = await open_upgraded(FIXTURES / "persisted" / store, tmp_path / "copy")
    provider = ObservabilityQueryProvider(DiagnosticReads(*upgraded.stores.values()))

    # Both are in the order of the Context directories.
    for context_id, expected in zip(
        upgraded.context_ids(), EXPECTED[store], strict=True
    ):
        steps, runs, spend = await upgraded.read(context_id, _figures)
        view = await provider.context_summary(context_id)
        summaries = {item.inference_id: item for item in view.inferences}

        for now, was in zip(steps, expected["steps"], strict=True):
            start, end, outcome, model, asked_ms, ran_ms, *tokens, cost = was
            assert now[0] == start
            assert end is None or now[1] == end
            if store == FAILED_BY_A_RESTART:
                assert (outcome, now[2]) == ("failed", "interrupted")
            else:
                assert now[2] == STEP_ENDED_AS.get(outcome, outcome)
            assert now[3:6] == (model, asked_ms, ran_ms)
            assert now[6:8] == (tokens, cost)
            # A receipt counts what was measured, and nothing for the rest.
            assert now[8] == pytest.approx(((asked_ms or 0) + (ran_ms or 0)) / 1000)

        was_runs = [] if store == NOT_ADMITTED else expected["runs"]
        for (shown, cost), was in zip(runs, was_runs, strict=True):
            phase, start, end, compute_ms, *tokens, was_cost = was
            usage = summaries[shown.inference_id].usage
            assert shown.phase.value in ENDED_AS.get(phase, {phase})
            assert shown.started_at == start
            assert end is None or shown.settled_at == end
            assert summaries[shown.inference_id].compute_ms == compute_ms
            assert [getattr(usage, name) for name in TOKENS] == [
                count or 0 for count in tokens
            ]
            assert cost == was_cost

        *tokens, was_cost = expected["spend"]
        assert [getattr(view.usage, name) for name in TOKENS] == [
            count or 0 for count in tokens
        ]
        assert spend.total_cost == was_cost
    await upgraded.close()


async def test_the_receipt_sums_of_released_work_read_no_archive_body(
    tmp_path: Path,
) -> None:
    source = FIXTURES / "persisted/released_step_work_1/three_steps/instance"
    upgraded = await open_upgraded(source, tmp_path / "copy")
    (context_id,) = upgraded.context_ids()
    measured = await upgraded.read(context_id, work_facts)
    # A body that is read from now on is refused: it no longer matches.
    (database,) = (tmp_path / "copy").glob("contexts/*/domain.db")
    with closing(sqlite3.connect(database)) as connection, connection:
        damaged = connection.execute(
            "UPDATE object SET body = '{}' WHERE kind = 'code_run_archive'"
        )
        assert damaged.rowcount == len(measured) > 0

    assert await upgraded.read(context_id, work_facts) == measured
    await upgraded.close()


async def test_observability_sums_of_released_work_read_no_archive_or_operation_body(
    tmp_path: Path,
) -> None:
    source = FIXTURES / "persisted/released_step_work_1/three_steps/instance"
    upgraded = await open_upgraded(source, tmp_path / "three_steps")
    try:
        (context_id,) = upgraded.context_ids()
        provider = ObservabilityQueryProvider(
            DiagnosticReads(*upgraded.stores.values())
        )
        expected_context = await provider.context_summary(context_id)
        (inference,) = expected_context.inferences
        expected_inference = await provider.inference_series(
            context_id, inference.inference_id, limit=1
        )
        first_run_id = expected_inference.turns[0].code_run_id
        assert first_run_id is not None

        (database,) = (tmp_path / "three_steps").glob("contexts/*/domain.db")
        with closing(sqlite3.connect(database)) as connection, connection:
            damaged_archives = connection.execute(
                "UPDATE object SET body = '{}' "
                "WHERE kind = 'code_run_archive' AND key != ?",
                (str(first_run_id),),
            )
            assert damaged_archives.rowcount == 2
        # Unpaged turns' totals must not decode their archive bodies.
        after_partial = await provider.inference_series(
            context_id, inference.inference_id, limit=1
        )
        assert after_partial.summary == expected_inference.summary

        with closing(sqlite3.connect(database)) as connection, connection:
            connection.execute(
                "UPDATE object SET body = '{}' "
                "WHERE kind IN ('code_run_archive', 'operation')"
            )
        assert await provider.context_summary(context_id) == expected_context
    finally:
        await upgraded.close()

    interrupted_source = (
        FIXTURES / "persisted/released_step_work_1/work_fact_before_receipt/instance"
    )
    interrupted = await open_upgraded(interrupted_source, tmp_path / "interrupted")
    try:
        provider = ObservabilityQueryProvider(
            DiagnosticReads(*interrupted.stores.values())
        )
        expected_by_context = {
            cid: await provider.context_summary(cid)
            for cid in interrupted.context_ids()
        }
        for database in (tmp_path / "interrupted").glob("contexts/*/domain.db"):
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute(
                    "UPDATE object SET body = '{}' "
                    "WHERE kind IN ('code_run_archive', 'operation')"
                )
        for cid, expected in expected_by_context.items():
            assert await provider.context_summary(cid) == expected
    finally:
        await interrupted.close()
