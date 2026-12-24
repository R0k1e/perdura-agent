"""Which source versions a call or an entry rests on, asked before comparing them.

The sources themselves are files and pages: reading them needs time, so each of
these answers is complete and the comparison asks the Context nothing more.
"""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.source_version import SourceRead
from perdura.kernel.context.code_run_state import CodeRunClaim, CodeRunId
from perdura.kernel.context.rows import SOURCE_VERSION_READER
from perdura.kernel.context.section_rows import read_sections
from perdura.kernel.context.source_basis import maintained_entries
from perdura.kernel.context.source_rows import (
    entry_reads,
    instructions_read,
    required_reads,
)
from perdura.kernel.inbox.claims import goal_revision
from perdura.kernel.messaging.rows import RowReader


@dataclass(frozen=True)
class RestingSource:
    """One recorded read, the entries that rest on it, and the code that made it."""

    read: SourceRead
    entries: tuple[str, ...]
    read_by: CodeRunId | None


@dataclass(frozen=True)
class RestingSources:
    """What the entries a Maintenance inference edits rest on now."""

    sources: tuple[RestingSource, ...]
    # The instructions as they are, which the Runtime itself owns.
    instructions: SourceRead


def current_instructions(rows: RowReader) -> SourceRead:
    """The Context's instructions at their revision now."""

    return instructions_read(rows, goal_revision(rows))


def reads_of_call(
    rows: RowReader, references: tuple[str, ...], claim: CodeRunClaim
) -> tuple[tuple[str, SourceRead], ...]:
    """Each version a call rests on, beside the reference that names it."""

    return tuple(
        dict.fromkeys(
            (reference, read)
            for reference in references
            for read in required_reads(rows, reference, claim)
        )
    )


def resting_sources(rows: RowReader) -> RestingSources:
    """Every version the maintained entries rest on, each once."""

    resting: dict[SourceRead, list[str]] = {}
    for entry in maintained_entries(read_sections(rows)):
        for read in entry_reads(rows, entry):
            if read.version is not None:
                resting.setdefault(read, []).append(entry.id)
    return RestingSources(
        sources=tuple(
            RestingSource(read, tuple(entries), _reader_of(rows, read))
            for read, entries in resting.items()
        ),
        instructions=current_instructions(rows),
    )


def _reader_of(rows: RowReader, read: SourceRead) -> CodeRunId | None:
    """The CodeRun that made one read, whose record the Agent can page."""

    if read.version is None:
        return None
    reader = rows.get(
        SOURCE_VERSION_READER,
        read.source,
        read.version.kind.value,
        read.version.value,
    )
    return None if reader is None else reader.code_run_id


__all__ = [
    "RestingSource",
    "RestingSources",
    "current_instructions",
    "reads_of_call",
    "resting_sources",
]
