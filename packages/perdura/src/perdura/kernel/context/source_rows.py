"""What a conclusion rests on, answered from the Context's own rows.

A settled Operation records which version of which source it read. Everything
else that rests on a source reaches it through those records: a CodeRun through
the Operations it made, a context entry through the reads it carries or the
CodeRun it cites, and a completed WorkItem through the reads its completion
named.
"""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.execution.source_version import (
    SourceRead,
    SourceVersion,
    SourceVersionKind,
    latest_reads,
)
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunSettlement,
    CodeRunSubmission,
)
from perdura.kernel.context.context_editing import instructions_entry
from perdura.kernel.context.context_sections import (
    CitedReads,
    ContextEdit,
    ContextEntry,
    ContextSegment,
    EditSources,
)
from perdura.kernel.context.rows import (
    CODE_RUN_SETTLEMENT,
    MESSAGE,
    OPERATION,
    SECTION_ENTRY,
    SOURCE_READERS,
    WORK_ITEM,
    context_of,
)
from perdura.kernel.context.section_rows import read_sections, sections_head
from perdura.kernel.context.source_basis import (
    SourceNotRecorded,
    is_path,
    is_url,
    maintained_entries,
)
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId, OperationId


def instructions_read(rows: RowReader, revision: int) -> SourceRead:
    """The Context's instructions as they were at one revision."""

    return SourceRead(
        source=instructions_entry(context_of(rows)).id,
        version=SourceVersion(kind=SourceVersionKind.REVISION, value=str(revision)),
    )


def code_run_reads(
    rows: RowReader, claims: Iterable[MessageId]
) -> tuple[SourceRead, ...]:
    """The last version of each source these CodeRuns read."""

    return latest_reads(
        tuple(
            read
            for claim_id in claims
            for operation in rows.where(OPERATION, "claim", str(claim_id))
            for read in operation.sources
        )
    )


def latest_read_of(
    rows: RowReader, source: str, *, claim_id: MessageId
) -> tuple[SourceRead, ...]:
    """The version this code read, else the latest this Context read.

    A file that came from a download also rests on the page it came from, for
    as long as it holds the downloaded bytes.
    """

    own = {read.source: read for read in code_run_reads(rows, (claim_id,))}
    readers = rows.get(SOURCE_READERS, source)
    if readers is None:
        return ()
    found = own.get(source)
    if found is not None and not is_path(source):
        return (found,)
    found = found or _read_by(rows, readers.read_by, source)
    if found is None:
        return ()
    if (
        readers.downloaded_by is None
        or (not is_path(source) and readers.downloaded_by != readers.read_by)
        or _read_by(rows, readers.downloaded_by, source) != found
    ):
        return (found,)
    download = rows.get(OPERATION, str(readers.downloaded_by))
    return (
        found,
        *(
            read
            for read in (() if download is None else download.sources)
            if is_url(read.source) and read.version is not None
        ),
    )


def cited_reads(
    rows: RowReader, reference: str, claim: CodeRunClaim
) -> tuple[SourceRead, ...]:
    """The versions one reference rests on, empty when none was recorded."""

    if reference == instructions_entry(context_of(rows)).id:
        return (instructions_read(rows, claim.goal_revision),)
    if is_path(reference) or is_url(reference):
        return latest_read_of(rows, reference, claim_id=claim.claim_id)
    settled = rows.get(CODE_RUN_SETTLEMENT, reference)
    if settled is not None:
        return _settled_reads(rows, settled)
    entry = _entry(rows, reference)
    if entry is not None:
        return entry_reads(rows, entry)
    item = rows.get(WORK_ITEM, reference)
    if item is not None:
        return item.sources
    operation = rows.get(OPERATION, reference)
    return () if operation is None else operation.sources


def required_reads(
    rows: RowReader, reference: str, claim: CodeRunClaim
) -> tuple[SourceRead, ...]:
    """The comparable versions a call rests on; refuse one nothing can check."""

    reads = cited_reads(rows, reference, claim)
    unversioned = next((read.source for read in reads if read.version is None), None)
    if unversioned is not None:
        raise SourceNotRecorded(
            reference,
            f"No version of {unversioned} was recorded, so {reference} cannot be "
            "checked; nothing was done. Read what you need again and decide on "
            "what it says now.",
        )
    if reads or _immutable(rows, reference):
        return reads
    raise SourceNotRecorded(
        reference,
        f"No read of {reference} is recorded, so it cannot be checked; nothing was "
        "done. Read the source in this code, or name what did read it.",
    )


def entry_reads(rows: RowReader, entry: ContextEntry) -> tuple[SourceRead, ...]:
    """The versions one entry rests on.

    An entry the Runtime appended for a CodeRun names only that CodeRun, and
    rests on what it rested on.
    """

    return entry.reads or latest_reads(
        tuple(
            read
            for reference in entry.sources
            if (settled := rows.get(CODE_RUN_SETTLEMENT, reference)) is not None
            for read in _settled_reads(rows, settled)
        )
    )


def edit_sources(
    rows: RowReader,
    edit: ContextEdit,
    claim: CodeRunClaim,
    submission: CodeRunSubmission,
) -> EditSources:
    """What the entries this edit writes rest on, from the recorded reads."""

    changed = [
        item
        for part in (edit.standing, edit.history, edit.tail)
        if part is not None
        for item in part.entries
        if item.text is not None or item.sources is not None
    ]
    references = dict.fromkeys(
        reference for item in changed for reference in item.sources or ()
    )
    edited = {item.id for item in changed if item.id is not None}
    held = (
        {
            read.source
            for entry in maintained_entries(read_sections(rows))
            if entry.id in edited
            for read in entry.reads
        }
        if edited
        else set()
    )
    return EditSources(
        cited=tuple(
            CitedReads(reference=reference, reads=reads)
            for reference in references
            if (reads := cited_reads(rows, reference, claim))
        ),
        renewed=tuple(
            read
            for read in (
                *code_run_reads(rows, _inference_claims(rows, submission, claim)),
                instructions_read(rows, claim.goal_revision),
            )
            if read.source in held
        )
        if held
        else (),
    )


def _inference_claims(
    rows: RowReader, submission: CodeRunSubmission, claim: CodeRunClaim
) -> tuple[MessageId, ...]:
    """The CodeRuns of the Inference that submitted this one, itself last."""

    origin = submission.inference_origin
    if origin is None:
        return (claim.claim_id,)
    chain = f"inference:{origin.operation_id}"
    return (
        *(
            settled.claim.claim_id
            for settled in rows.where(CODE_RUN_SETTLEMENT, "chain", chain)
        ),
        claim.claim_id,
    )


def _read_by(
    rows: RowReader, operation_id: OperationId, source: str
) -> SourceRead | None:
    operation = rows.get(OPERATION, str(operation_id))
    if operation is None:
        return None
    # The last version it read of a source it read more than once.
    return {read.source: read for read in operation.sources}.get(source)


def _settled_reads(
    rows: RowReader, settled: CodeRunSettlement
) -> tuple[SourceRead, ...]:
    """What one CodeRun read, and the instructions it ran under."""

    return (
        *code_run_reads(rows, (settled.claim.claim_id,)),
        instructions_read(rows, settled.claim.goal_revision),
    )


def _entry(rows: RowReader, entry_id: str) -> ContextEntry | None:
    """One entry; while Maintenance runs, the one of the revision it edits."""

    staged = sections_head(rows).maintenance
    if staged is not None:
        for entry in (*staged.standing, *staged.history, *staged.tail):
            if entry.id == entry_id:
                return entry
    held = rows.get(SECTION_ENTRY, entry_id)
    if held is None or (staged is not None and held.segment is not ContextSegment.TAIL):
        return None
    return held.entry


def _immutable(rows: RowReader, reference: str) -> bool:
    """Whether a reference rests only on messages, which never change."""

    if rows.get(MESSAGE, reference) is not None:
        return True
    entry = _entry(rows, reference)
    return (
        entry is not None
        and bool(entry.sources)
        and all(
            rows.get(MESSAGE, source) is not None
            or rows.get(CODE_RUN_SETTLEMENT, source) is not None
            for source in entry.sources
        )
    )


__all__ = [
    "cited_reads",
    "code_run_reads",
    "edit_sources",
    "entry_reads",
    "instructions_read",
    "latest_read_of",
    "required_reads",
]
