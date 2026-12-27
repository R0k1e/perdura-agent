"""The code of a CodeRun lies in its row; the log and the context only name it."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_store import SOURCE
from helpers.lived_context import LivedContext, open_lived_context
from helpers.python_values import encoded_python_value
from perdura.abi.json import JsonObject
from perdura.abi.notice.message_history import MessageHistoryRecord
from perdura.abi.plugin.provider import ModelCompletion, ModelToolCall
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.kernel.context.code_run_definitions import (
    CODE_RUN_SUBMITTED,
    CodeRunSubmitted,
    SubmitCodeRun,
)
from perdura.kernel.context.code_run_state import (
    SUBMIT_CODE_RUN,
    CodeRunId,
    CodeRunSubmission,
)
from perdura.kernel.context.context_sections import (
    CodeEntry,
    ContextEdit,
    ContextEditEntry,
    ContextEntry,
    ContextEntryRead,
    ContextSegmentEdit,
    HeldEntry,
)
from perdura.kernel.context.rows import CODE_RUN, SECTION_ENTRY
from perdura.kernel.context.section_rows import read_sections, sections_head
from perdura.kernel.context.submitted_code import code_of, whole_answer
from perdura.kernel.execution.models import text_sha256
from perdura.kernel.execution.namespace_state import CodeRuntimePreparation
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.primitive.identities import LogPosition, MessageId, OccurredAt

pytestmark = pytest.mark.anyio

_CODE = "total = 6 * 7\nprint('é', total)"


async def _answers_with(
    context: LivedContext, arguments: JsonObject, *, runs: str = _CODE
) -> dict[str, object]:
    """The model answers with this code call, of which the parser made `runs`."""

    inference = await context.answers(await context.hears("Go"))
    answer = ModelCompletion(
        content="I count.",
        usage=UsageMetrics(input_tokens=3, output_tokens=1, total_tokens=4),
        finish_reason="tool_calls",
        tool_calls=(ModelToolCall(call_id="call", name="code", arguments=arguments),),
    ).model_dump(mode="json")
    await context.happens(
        SUBMIT_CODE_RUN,
        SubmitCodeRun(
            submission=CodeRunSubmission(
                code_run_id=CodeRunId("one"),
                context_id=context.store.context_id,
                canonical_code=runs,
                inputs=CodeRuntimePreparation(args=encoded_python_value({})),
                inference_origin=inference.origin,
                inference_turn=0,
                title="Count é",
            ),
            provider_completion=answer,
            requested_at=OccurredAt(context.time),
            message_id=MessageId("one:submitted"),
            occurred_at=OccurredAt(context.time),
            source=SOURCE,
        ),
    )
    return answer


async def _submissions(context: LivedContext) -> dict[str, MessageHistoryRecord]:
    """The log's entries of submitted code, as raw history shows them."""

    page = await context.store.log.read_history(after=LogPosition(0), limit=100)
    return {
        str(record.data["code_run_id"]): record
        for record in page.records
        if record.message_name == CODE_RUN_SUBMITTED and isinstance(record.data, dict)
    }


@pytest.mark.parametrize(
    ("arguments", "runs", "said_as_written"),
    [
        ({"title": "Count é", "code": _CODE, "wait": 5}, _CODE, True),
        # The parser replaced its quotation marks, so the answer keeps its own.
        ({"code": "print(“é”)"}, 'print("é")', False),
        # A call that only cancels has no code; what runs is a None.
        ({"code": None, "cancel": ["other"]}, "None", False),
    ],
)
async def test_the_answer_of_the_model_reads_back_as_it_was_given(
    tmp_path: Path, arguments: JsonObject, runs: str, said_as_written: bool
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        answer = await _answers_with(context, arguments, runs=runs)
        logged = (await _submissions(context))["one"]
        fact = CodeRunSubmitted.model_validate(logged.data)
        whole = await context.store.read(lambda rows: whole_answer(rows, fact))
        code = await context.store.read(lambda rows: code_of(rows, CodeRunId("one")))
    finally:
        await context.close()

    assert code == runs
    assert whole == answer
    kept = json.dumps(logged.data)
    assert (json.dumps(arguments["code"]) in kept) is not said_as_written
    assert logged.named is not None and isinstance(logged.named.stored, dict)
    assert logged.named.stored["canonical_code"] == runs


async def _stored(context: LivedContext, code_run_id: str) -> ContextEntry | object:
    (held,) = await context.store.read(
        lambda rows: [
            row.entry
            for row in rows.all(SECTION_ENTRY)
            if (
                row.entry.code_run_id == code_run_id
                if isinstance(row.entry, CodeEntry)
                else isinstance(row.entry, ContextEntry)
                and row.entry.kind == "code"
                and row.entry.sources == (code_run_id,)
            )
        ]
    )
    return held


async def _edited(context: LivedContext) -> dict[str, HeldEntry]:
    """The tail that the next Maintenance publishes, by the code or id it names."""

    head = await context.store.read(sections_head)
    assert head.pending is not None
    return {
        entry.code_run_id if isinstance(entry, CodeEntry) else entry.id: entry
        for entry in head.pending
    }


async def test_the_context_names_code_until_the_agent_rewrites_it(
    tmp_path: Path,
) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        inference = await context.answers(await context.hears("Go"))
        for turn, name in enumerate(("one", "two")):
            claim = await context.runs(
                name, inference, code=_CODE, turn=turn, title=f"Count {name}"
            )
            if name == "one":
                await context.ends(claim)
        assert isinstance(await _stored(context, "one"), CodeEntry)
        before = await context.store.read(read_sections)
        edited = next(entry for entry in before.tail if entry.sources == ("one",))
        assert edited.text == f'one "Count one"\n{_CODE}'

        await context.ends(
            claim,
            edit=ContextEdit(
                version=before.head.version,
                tail=ContextSegmentEdit(
                    base=tuple(
                        ContextEntryRead(id=entry.id, digest=text_sha256(entry.text))
                        for entry in before.tail
                    ),
                    entries=tuple(
                        ContextEditEntry(
                            id=entry.id, text="Counted." if entry is edited else None
                        )
                        for entry in before.tail
                    ),
                ),
            ),
        )
        waiting = await _edited(context)
        rewritten = waiting[edited.id]
        assert isinstance(rewritten, ContextEntry) and rewritten.text == "Counted."
        assert isinstance(waiting["two"], CodeEntry)
        assert isinstance(await _stored(context, "one"), CodeEntry)
        after = (await context.store.read(read_sections)).tail
        assert f'two "Count two"\n{_CODE}' in [entry.text for entry in after]
    finally:
        await context.close()


async def test_damaged_code_is_named_and_other_code_still_runs(tmp_path: Path) -> None:
    path = tmp_path / "domain.db"
    context = await open_lived_context(path)
    try:
        for name in ("damaged", "whole"):
            await context.ends(await context.runs(name, code=f"{name} = 1"))
        with closing(sqlite3.connect(path)) as connection, connection:
            changed = connection.execute(
                "UPDATE object SET body = X'7b7d' WHERE kind = ? AND key LIKE ?",
                (CODE_RUN.name, "%damaged%"),
            )
            assert changed.rowcount == 1

        shown = await _submissions(context)
        assert shown["damaged"].named is not None
        assert "checksum" in str(shown["damaged"].named.unreadable)
        assert shown["whole"].named is not None
        assert shown["whole"].named.unreadable is None
        with pytest.raises(StoredRowInvalid, match="damaged"):
            await context.store.read(lambda rows: code_of(rows, CodeRunId("damaged")))

        await context.ends(await context.runs("later", code="later = 1"))
        assert await context.store.read(
            lambda rows: [code_of(rows, CodeRunId(name)) for name in ("whole", "later")]
        ) == ["whole = 1", "later = 1"]
    finally:
        await context.close()


async def test_an_edit_reads_no_code_it_leaves_as_it_was(tmp_path: Path) -> None:
    context = await open_lived_context(tmp_path / "domain.db")
    try:
        inference = await context.answers(await context.hears("Go"))
        await context.ends(await context.runs("one", inference, code=_CODE, turn=0))
        claim = await context.runs("two", inference, code=_CODE, turn=1)
        before = await context.store.read(read_sections)
        held = await context.store.read(lambda rows: rows.all(SECTION_ENTRY))
        shown = {entry.id: len(entry.text) for entry in before.tail}
        assert {row.entry.id: row.chars for row in held} == shown

        # What a row no longer holds cannot be read.
        await context.store.step(lambda tx: tx.delete(tx.get(CODE_RUN, "one")))
        said = before.tail[0]
        await context.ends(
            claim,
            edit=ContextEdit(
                version=before.head.version,
                tail=ContextSegmentEdit(
                    base=tuple(
                        ContextEntryRead(id=entry.id, digest=text_sha256(entry.text))
                        for entry in before.tail
                    ),
                    entries=tuple(
                        ContextEditEntry(
                            id=entry.id, text="Asked to go." if entry is said else None
                        )
                        for entry in before.tail
                    ),
                ),
            ),
        )

        waiting = await _edited(context)
        rewritten = waiting[said.id]
        assert isinstance(rewritten, ContextEntry) and rewritten.text == "Asked to go."
        assert isinstance(waiting["one"], CodeEntry)
        with pytest.raises(ValueError, match="names code this Context does not hold"):
            await context.store.read(read_sections)
    finally:
        await context.close()
