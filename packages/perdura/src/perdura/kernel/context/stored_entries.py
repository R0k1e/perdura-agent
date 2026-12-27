"""How an entry of the context is stored: by name while it shows an object as it is.

A Message and submitted code never change, so an entry the Agent did not rewrite
is stored as the one it shows, and its text is made again from that row.
"""

from __future__ import annotations

import json
from collections.abc import Sequence

from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.context_sections import (
    CodeEntry,
    ContextEntry,
    ContextSegment,
    HeldEntry,
    MessageEntry,
    StoredContextEntry,
)
from perdura.kernel.context.context_tail import CODE_KIND, MESSAGE_KIND, fact_entry_id
from perdura.kernel.context.entry_text import entry_showing
from perdura.kernel.context.message_entry import message_entry
from perdura.kernel.context.rows import (
    CODE_RUN,
    MESSAGE,
    context_of,
)
from perdura.kernel.context.submitted_code import (
    TitledCode,
    titled_code,
    titled_codes,
)
from perdura.kernel.messaging.rows import RowReader


def code_entry(rows: RowReader, code_run_id: CodeRunId) -> ContextEntry:
    """Submitted code as the model reads it in its context."""

    return entry_of_code(code_run_id, titled_code(rows, code_run_id))


def entry_of_code(code_run_id: CodeRunId, submitted: TitledCode) -> ContextEntry:
    """This code as an entry shows it, wherever it is held."""

    title, code = submitted
    head = str(code_run_id)
    if title is not None:
        head += f" {json.dumps(title, ensure_ascii=False)}"
    return entry_showing(
        fact_entry_id(CODE_KIND, str(code_run_id)),
        CODE_KIND,
        f"{head}\n",
        code,
        sources=(str(code_run_id),),
    )


def code_reference(rows: RowReader, code_run_id: CodeRunId) -> CodeEntry:
    """What the tail keeps of code, whose row holds it."""

    shown = code_entry(rows, code_run_id)
    return CodeEntry(id=shown.id, code_run_id=str(code_run_id), chars=len(shown.text))


def stored_entry(
    rows: RowReader, segment: ContextSegment, order: int, entry: ContextEntry
) -> StoredContextEntry:
    """An entry in its place: one that shows an object as it is only names it."""

    named = _named(rows, entry)
    keeps_text = named is None or shown_entry(rows, named) != entry
    return StoredContextEntry(
        segment=segment, order=order, entry=entry if keeps_text else named
    )


def _named(rows: RowReader, entry: ContextEntry) -> MessageEntry | CodeEntry | None:
    """The object an entry may show, by its kind and its only source."""

    if len(entry.sources) != 1:
        return None
    source = entry.sources[0]
    if entry.kind == MESSAGE_KIND:
        posted = rows.get(MESSAGE, source)
        if posted is not None:
            return MessageEntry(
                id=entry.id,
                message_id=posted.message_id,
                chars=len(entry.text),
                version=entry.version,
            )
    if entry.kind == CODE_KIND and rows.get(CODE_RUN, source) is not None:
        return CodeEntry(
            id=entry.id,
            code_run_id=source,
            chars=len(entry.text),
            version=entry.version,
        )
    return None


def shown_entry(rows: RowReader, entry: HeldEntry) -> ContextEntry:
    """A stored entry with its text."""

    return shown_entries(rows, (entry,))[0]


def shown_entries(
    rows: RowReader, entries: Sequence[HeldEntry]
) -> tuple[ContextEntry, ...]:
    """Stored entries with their texts, which one question for each kind reads."""

    posted = rows.named(
        MESSAGE,
        [str(entry.message_id) for entry in entries if isinstance(entry, MessageEntry)],
    )
    submitted = titled_codes(
        rows,
        [
            CodeRunId(entry.code_run_id)
            for entry in entries
            if isinstance(entry, CodeEntry)
        ],
    )

    def shown(entry: HeldEntry) -> ContextEntry:
        if isinstance(entry, ContextEntry):
            return entry
        if isinstance(entry, MessageEntry):
            message = posted.get(str(entry.message_id))
            if message is None:
                raise ValueError(
                    "A context entry names a Message this Context does not hold; "
                    f"message_id={entry.message_id!r}"
                )
            text = message_entry(context_of(rows), message)
        else:
            code_run_id = CodeRunId(entry.code_run_id)
            code = submitted.get(code_run_id)
            if code is None:
                raise ValueError(
                    "A context entry names code this Context does not hold; "
                    f"code_run_id={entry.code_run_id!r}"
                )
            text = entry_of_code(code_run_id, code)
        return text.model_copy(update={"version": entry.version})

    return tuple(shown(entry) for entry in entries)


__all__ = [
    "code_entry",
    "code_reference",
    "entry_of_code",
    "shown_entries",
    "shown_entry",
    "stored_entry",
]
