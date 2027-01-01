"""A question reuses a kept answer only on the very rows that answer is of."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT, ContextStore, open_context_store
from helpers.damaged_rows import damaged_store_rows
from perdura.abi.execution.context import ExecutionSettings
from perdura.infra.persistence.message_log.context_row_reads import ContextRowReader
from perdura.kernel.context.now import context_now
from perdura.kernel.context.reads import ContextRows, StandingAnswers, StandingQuestion
from perdura.kernel.context.rows import INPUT, SETTINGS, SUBSCRIPTION
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowPage, RowStore, StoredRow

pytestmark = pytest.mark.anyio


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[ContextStore]:
    opened = await open_context_store(tmp_path / "domain.db")
    yield opened
    await opened.log.close()


@pytest.fixture
async def reader(store: ContextStore) -> AsyncIterator[ContextRowReader]:
    opened = ContextRowReader(store.log.path, CONTEXT)
    yield opened
    opened.close()


def _model(rows: ContextRows) -> str:
    return context_now(rows).record.declarations.settings.default_model_id


async def test_a_snapshot_newer_than_the_answers_is_read(
    store: ContextStore, reader: ContextRowReader
) -> None:
    """The answers were taken, then a commit came, and only then the rows."""

    answers = StandingAnswers(reader.read(lambda rows: rows.position))
    before = reader.read(_model, answers)
    await store.step(
        lambda tx: tx.put(ExecutionSettings(default_model_id="another-model"))
    )
    assert before != "another-model"
    assert reader.read(_model, answers) == "another-model"


async def test_answers_without_a_position_are_of_the_first_rows_asked(
    store: ContextStore, reader: ContextRowReader
) -> None:
    answers = StandingAnswers()
    before = reader.read(context_now, answers)
    assert answers.find(context_now) is not None
    await store.step(
        lambda tx: tx.put(ExecutionSettings(default_model_id="another-model"))
    )
    after = reader.read(context_now, answers)
    assert after.record.declarations.settings.default_model_id == "another-model"
    kept = answers.find(context_now)
    assert kept is not None
    assert kept.answer == before


async def test_a_question_rests_on_what_a_question_inside_it_read(
    reader: ContextRowReader,
) -> None:
    def fail(rows: ContextRows) -> None:
        rows.all(SUBSCRIPTION)
        raise LookupError("Nothing is due")

    inner = StandingQuestion(fail)

    def ask(rows: ContextRows) -> int:
        rows.get(SETTINGS, "singleton")
        with pytest.raises(LookupError):
            inner(rows)
        return 1

    outer = StandingQuestion(ask)
    position = reader.read(lambda rows: rows.position)
    for written in (SETTINGS.name, SUBSCRIPTION.name):
        answers = StandingAnswers(position)
        reader.read(outer, answers)
        assert answers.find(outer) is not None
        assert answers.after({written}, position).find(outer) is None
        assert answers.after({"another kind"}, position).find(outer) is not None


async def test_a_number_from_a_lookup_ends_with_a_commit_to_its_kind(
    reader: ContextRowReader,
) -> None:
    taken = StandingQuestion(lambda rows: rows.counts(INPUT, "untold").total())
    position = reader.read(lambda rows: rows.position)
    answers = StandingAnswers(position)

    assert reader.read(taken, answers) == 0
    assert answers.find(taken) is not None
    assert answers.after({INPUT.name}, position).find(taken) is None


class _WithoutSettings:
    """A view that hides one kind of row."""

    def __init__(self, stored: RowStore) -> None:
        self._stored = stored

    def get(self, kind: str, key: str) -> StoredRow | None:
        return None if kind == SETTINGS.name else self._stored.get(kind, key)

    def select(self, kind: str, page: RowPage) -> Iterable[StoredRow]:
        return self._stored.select(kind, page)

    def select_kinds(self, kinds: tuple[str, ...]) -> Iterable[StoredRow]:
        return self._stored.select_kinds(kinds)

    def kinds(self) -> Iterable[str]:
        return self._stored.kinds()

    def values(self, kind: str, lookup: str) -> Iterable[str]:
        return self._stored.values(kind, lookup)

    def identities(self, kind: str) -> Iterable[str]:
        return self._stored.identities(kind)

    def count(self, kind: str, page: RowPage) -> int:
        return self._stored.count(kind, page)

    def keys(self, kind: str, lookup: tuple[str, str]) -> Iterable[tuple[int, str]]:
        return self._stored.keys(kind, lookup)

    def put(
        self, kind: str, key: str, body: str, lookups: tuple[tuple[str, str], ...]
    ) -> None:
        raise TypeError("A view writes nothing")

    def delete(self, kind: str, key: str) -> None:
        raise TypeError("A view writes nothing")


@pytest.mark.parametrize("named", (True, False))
async def test_a_view_neither_takes_nor_leaves_an_answer_it_would_change(
    store: ContextStore, reader: ContextRowReader, named: bool
) -> None:
    await store.step(lambda tx: tx.put(ExecutionSettings(default_model_id="stored")))
    settings = StandingQuestion(lambda rows: rows.get(SETTINGS, "singleton"))

    def viewed(rows: ContextRows) -> ExecutionSettings | None:
        kind = SETTINGS.name if named else None
        return settings(rows.seen_through(_WithoutSettings, kind))

    answers = StandingAnswers(reader.read(lambda rows: rows.position))
    # Asked through the view first, then plainly, then through the view again.
    assert reader.read(viewed, answers) is None
    plain = reader.read(settings, answers)
    assert plain is not None and plain.default_model_id == "stored"
    assert reader.read(viewed, answers) is None


async def test_nothing_is_kept_once_a_row_turned_out_to_be_damaged(
    store: ContextStore, reader: ContextRowReader
) -> None:
    """Damage comes without a commit, and a reader that goes on tells nobody of it."""

    await store.step(lambda tx: tx.put(ExecutionSettings(default_model_id="stored")))
    answers = StandingAnswers(reader.read(lambda rows: rows.position))
    settings = StandingQuestion(lambda rows: rows.sound_row(SETTINGS, "singleton"))
    assert reader.read(settings, answers) is not None
    with damaged_store_rows(store.log.path, SETTINGS.name):
        for _again in range(2):
            found = reader.read(
                lambda rows: rows.readable(SETTINGS, RowPage()), answers
            )
            assert [type(row) for _number, row in found] == [StoredRowInvalid]
            assert reader.read(settings, answers) is None
            assert answers.find(settings) is None
