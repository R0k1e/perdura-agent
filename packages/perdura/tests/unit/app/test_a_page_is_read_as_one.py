"""What a page shows of a Context is asked for in sets, not one by one."""

import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_store import CONTEXT
from helpers.lived_context import open_lived_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.app.channel_views import message_views
from perdura.app.directory_rows import directory_facts
from perdura.infra.persistence.message_log.context_row_reads import ContextRowReader
from perdura.kernel.context.reads import ContextRows, StandingAnswers
from perdura.kernel.context.rows import INFERENCE, MESSAGE
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.messaging.rows import RowPage, RowSet
from perdura.kernel.run.failure import RunFailure


async def _statements(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
    question: Callable[[ContextRows], object],
    *,
    rounds: int,
) -> int:
    """How many statements answer it once the Context heard and did so much."""

    context = await open_lived_context(path)
    for number in range(rounds):
        inference = await context.answers(await context.hears(f"Question {number}"))
        await context.concludes(inference)
    for number in range(rounds):
        await context.hears(f"Unread {number}")
    asked: list[str] = []
    connect = sqlite3.connect

    def traced(
        database: str, *, uri: bool, check_same_thread: bool
    ) -> sqlite3.Connection:
        connection = connect(database, uri=uri, check_same_thread=check_same_thread)
        connection.set_trace_callback(asked.append)
        return connection

    with monkeypatch.context() as watched:
        watched.setattr(sqlite3, "connect", traced)
        with closing(ContextRowReader(path, CONTEXT)) as reader:
            reader.read(question)
    await context.close()
    return len(asked)


async def test_a_longer_history_takes_no_more_statements_for_a_row_of_the_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    few, many = [
        await _statements(
            tmp_path / f"{rounds}.db", monkeypatch, directory_facts, rounds=rounds
        )
        for rounds in (2, 9)
    ]
    assert many == few


async def test_a_conversation_is_asked_for_once_however_many_messages_it_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    few, many = [
        await _statements(
            tmp_path / f"{rounds}.db",
            monkeypatch,
            lambda rows: message_views(rows, rows.all(MESSAGE)),
            rounds=rounds,
        )
        for rounds in (2, 9)
    ]
    # Where its Inferences begin is found by halving: a step for each doubling.
    assert many - few <= (9).bit_length() - (2).bit_length()


async def test_a_bounded_page_reuses_the_inference_it_already_read(
    tmp_path: Path,
) -> None:
    path = tmp_path / "context.db"
    context = await open_lived_context(path)
    try:
        keys = []
        for text in ("first", "second", "third"):
            inference = await context.answers(await context.hears(text))
            await context.concludes(inference)
            keys.append(str(inference.origin.operation_id))

        def pages(rows: ContextRows) -> None:
            rows.read_ahead(RowSet(rows=((INFERENCE, keys[1]),)))
            named = rows.get(INFERENCE, keys[1])
            assert named is not None
            number = rows.number(INFERENCE, keys[1])
            assert number is not None
            newer = rows.page(INFERENCE, RowPage(after=number - 1, limit=2))
            older = rows.page(
                INFERENCE, RowPage(before=number + 1, limit=2, newest_first=True)
            )
            for page, expected in ((newer, keys[1:]), (older, keys[1::-1])):
                assert [str(row.origin.operation_id) for _, row in page] == expected
                assert page[0] == (number, named)
                assert page[0][1] is named

        with closing(ContextRowReader(path, CONTEXT)) as reader:
            reader.read(pages)
    finally:
        await context.close()


async def test_a_standing_failure_is_redacted_when_it_is_shown(tmp_path: Path) -> None:
    """A secret may be stored after the failure that names it was read."""

    path = tmp_path / "context.db"
    context = await open_lived_context(path)
    inference = await context.answers(await context.hears("Go"))
    await context.fails(
        inference,
        RunFailure(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(summary="refused sk-later"),
            agent_sentence="refused sk-later",
            exit_code=1,
        ),
    )
    with closing(ContextRowReader(path, CONTEXT)) as reader:
        answers = StandingAnswers()
        first = reader.read(directory_facts, answers).latest_inference
        kept = reader.read(directory_facts, answers).latest_inference
    await context.close()
    assert first is not None
    assert kept is first
    assert "sk-later" in first.summary(lambda text: text).model_dump_json()
    shown = kept.summary(lambda text: text.replace("sk-later", "[secret]"))
    assert "sk-later" not in shown.model_dump_json()
    assert "[secret]" in shown.model_dump_json()
