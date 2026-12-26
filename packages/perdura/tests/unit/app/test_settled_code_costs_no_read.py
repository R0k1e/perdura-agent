"""What a Context reads does not grow with the CodeRuns that have settled.

One settled CodeRun is made by real Commands. Its rows, whichever a settlement
leaves, are repeated under other identities, so the test holds whatever the
stored form is. The rows read at the store are counted, never the time.
"""

from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path

import pytest
from helpers.context_definitions import context_message_registry
from helpers.context_store import CONTEXT
from helpers.histories_on_rows import DashboardReads
from helpers.lived_context import LivedContext, open_lived_context
from helpers.long_context_reads import call_context
from helpers.rows_read import record_rows_read
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.tool.availability import AgentRole
from perdura.app.code_run_queries import CodeRunQueries
from perdura.app.context_work_now import work_now
from perdura.app.directory_rows import directory_facts
from perdura.infra.persistence.message_log.sqlite import SQLiteMessageLog
from perdura.kernel.context.events.firing_rows import startable_firings
from perdura.kernel.context.idle_rows import awaits_nothing, work_at_hand
from perdura.kernel.context.lane_rows import (
    controlled_inference,
    interrupted_maintenance,
    lane_work,
    open_calls,
)
from perdura.kernel.context.maintenance_rows import maintenance_to_start
from perdura.kernel.context.namespace_rows import namespace_lineage
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CONTEXT_KINDS, ContextTransaction
from perdura.kernel.execution.current_state_rows import (
    StateReading,
    running_code_entries,
)
from perdura.kernel.inbox.next_inference import forgotten_work, next_inference
from perdura.kernel.messaging.log_owner import LogOwnerId
from perdura.primitive.identities import OccurredAt
from returns.result import Success

_ONE = "settled-one"
_IN_ONE_COMMIT = 200
# What the prompt shows of past code; Maintenance keeps it short.
_PROMPT = frozenset({"section_entry", "sections"})


async def _settle_many(context: LivedContext, count: int) -> None:
    """Leave `count` settled CodeRuns, each with the rows a real one left."""

    inference = await context.answers(await context.hears("Work"))
    claim = await context.runs(_ONE, inference, write_names=("total",))
    await context.ends(claim)
    await context.concludes(inference)
    everything = await context.store.everything()
    left = [
        (CONTEXT_KINDS.named(kind), row.model_dump_json(by_alias=True))
        for kind, rows in everything.items()
        if kind not in _PROMPT
        for row in rows
        if _ONE in CONTEXT_KINDS.named(kind).key(row)
    ]
    assert {kind.name for kind, _body in left} >= {
        "code_run_record",
        "code_run_settlement",
    }

    def repeat(tx: ContextTransaction, numbers: range) -> None:
        for number in numbers:
            for kind, body in left:
                row = kind.parse(body.replace(_ONE, f"settled-{number}"))
                numbered = kind.name == "code_run_record"
                tx.put(row.model_copy(update={"seq": number}) if numbered else row)

    for start in range(1, count, _IN_ONE_COMMIT):
        numbers = range(start, min(start + _IN_ONE_COMMIT, count))
        await context.store.step(partial(repeat, numbers=numbers))


def _starts(rows: ContextRows) -> None:
    lane_work(rows)
    open_calls(rows)
    controlled_inference(rows)
    interrupted_maintenance(rows)
    startable_firings(rows, limit=8)
    namespace_lineage(rows, 2)


def _looks_for_open_work(rows: ContextRows) -> None:
    definitions = context_message_registry()
    lane_work(rows)
    work_now(rows)
    next_inference(rows, definitions)
    forgotten_work(rows, definitions)
    maintenance_to_start(rows, idle_seconds=1.0, min_tail_chars=1)
    running_code_entries(StateReading(rows=rows, now=OccurredAt(100.0)))


def _comes_to_rest(rows: ContextRows) -> None:
    assert work_at_hand(rows, lambda _entry: False) is None
    assert awaits_nothing(rows)


async def _reads(
    path: Path, monkeypatch: pytest.MonkeyPatch, *, settled: int
) -> dict[str, dict[str, int]]:
    """The rows each thing a Context does reads, after so many settled CodeRuns."""

    context = await open_lived_context(path, layer=AgentRole.WORKSPACE)
    await _settle_many(context, settled)
    await context.store.log.close()
    log = await SQLiteMessageLog.open(
        path,
        definitions=context_message_registry(),
        scope=MessageScope.CONTEXT,
        owner_id=LogOwnerId(str(CONTEXT)),
    )
    context.store.log = log
    pages = CodeRunQueries(DashboardReads(context.store), clock=lambda: OccurredAt(9.0))

    async def lists() -> None:
        first = await pages.list_code_runs(call_context(), CONTEXT, limit=5)
        assert isinstance(first, Success), first
        assert (len(first.unwrap().items), first.unwrap().total) == (5, settled)
        later = await pages.list_code_runs(call_context(), CONTEXT, after=4, limit=5)
        assert isinstance(later, Success), later
        assert [item.number for item in later.unwrap().items] == list(range(5, 10))
        await context.store.read(
            lambda rows: directory_facts(rows, redact=lambda text: text)
        )

    async def works() -> None:
        inference = await context.answers(await context.hears("Again"))
        claim = await context.runs("last", inference, write_names=("total",))
        await context.store.read(_looks_for_open_work)
        await context.ends(claim)
        await context.concludes(inference)

    asked: dict[str, Callable[[], Awaitable[object]]] = {
        "start": lambda: context.store.read(_starts),
        "listing": lists,
        "open work": lambda: context.store.read(_looks_for_open_work),
        "one more CodeRun": works,
        "rest": lambda: context.store.read(_comes_to_rest),
        "close": context.closes,
    }
    seen = record_rows_read(monkeypatch)
    try:
        counted = {}
        for name, ask in asked.items():
            seen.take(path)
            await ask()
            counted[name] = seen.take(path)
        return counted
    finally:
        await log.close()


async def test_twenty_thousand_settled_code_runs_are_read_as_twenty_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    few = await _reads(tmp_path / "few.db", monkeypatch, settled=20)
    many = await _reads(tmp_path / "many.db", monkeypatch, settled=20_000)

    assert many == few
    assert all(few.values()), few
