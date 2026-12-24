"""What a conclusion rests on, answered from the Context's own records.

A settled Operation records which version of which source it read. Everything
else that rests on a source reaches it through those records: a CodeRun through
the Operations it made, a context entry through the reads it carries or the
CodeRun it cites, and a completed WorkItem through the reads its completion
named.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator

from perdura.abi.execution.source_version import (
    SourceRead,
    SourceVersion,
    SourceVersionKind,
    latest_reads,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.code_run_state import (
    CodeRunClaim,
    CodeRunId,
    CodeRunSettlement,
)
from perdura.kernel.context.context_editing import instructions_entry
from perdura.kernel.context.context_sections import ContextEntry, ContextSections
from perdura.kernel.context.state import ContextState
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import MessageId, OperationId, WorkItemId

_DOWNLOAD = "web.download"


class SourceNotRecorded(Exception):
    """A reference names nothing whose version this Context recorded."""

    def __init__(self, reference: str, sentence: str) -> None:
        self.reference = reference
        self.agent_sentence = sentence
        super().__init__(sentence)


def is_path(source: str) -> bool:
    return source.startswith("/")


def is_url(source: str) -> bool:
    return "://" in source


def instructions_read(state: ContextState, revision: int) -> SourceRead:
    """The Context's instructions as they were at one revision."""

    return SourceRead(
        source=instructions_entry(state.record).id,
        version=SourceVersion(kind=SourceVersionKind.REVISION, value=str(revision)),
    )


def current_revision(state: ContextState, source: str) -> SourceVersion | None:
    """The version now of a source the Runtime itself owns."""

    current = instructions_read(state, state.code_runs.goal_revision.value)
    return current.version if current.source == source else None


def _read_operations(
    state: ContextState, claims: Iterable[MessageId]
) -> Iterator[NativeOperationRecord]:
    for claim_id in claims:
        for operation in state.operations.of_code_run(claim_id):
            if isinstance(operation, NativeOperationRecord) and operation.sources:
                yield operation


def inference_claims(state: ContextState, claim_id: MessageId) -> tuple[MessageId, ...]:
    """The CodeRuns of the inference that submitted this one, itself last."""

    submission = state.code_runs.running_submission(claim_id)
    origin = None if submission is None else submission.inference_origin
    if origin is None:
        return (claim_id,)
    chain = f"inference:{origin.operation_id}"
    return (
        *(
            item.claim.claim_id
            for item in state.code_runs.settled
            if item.progress_chain == chain
        ),
        claim_id,
    )


def code_run_reads(
    state: ContextState, claims: Iterable[MessageId]
) -> tuple[SourceRead, ...]:
    """The last version of each source these CodeRuns read."""

    return latest_reads(
        tuple(
            read
            for operation in _read_operations(state, claims)
            for read in operation.sources
        )
    )


def latest_read_of(
    state: ContextState, source: str, *, claim_id: MessageId | None
) -> tuple[SourceRead, ...]:
    """The version this code read, else the latest this Context read.

    A file that came from a download also rests on the page it came from, for
    as long as it holds the downloaded bytes.
    """

    own = (
        {read.source: read for read in code_run_reads(state, (claim_id,))}
        if (claim_id is not None)
        else {}
    )
    found = own.get(source)
    for operation in reversed(state.operations.operations):
        if found is not None and not is_path(source):
            break
        recorded = {read.source: read for read in operation.sources}
        if source not in recorded:
            continue
        found = found or recorded[source]
        if operation.request.name == _DOWNLOAD:
            if recorded[source] != found:
                break
            return (
                found,
                *(
                    read
                    for read in operation.sources
                    if is_url(read.source) and read.version is not None
                ),
            )
    return () if found is None else (found,)


def _settlement(state: ContextState, reference: str) -> CodeRunSettlement | None:
    return state.code_runs.settlement(CodeRunId(reference))


def entry_reads(state: ContextState, entry: ContextEntry) -> tuple[SourceRead, ...]:
    """The versions one entry rests on.

    An entry the Runtime appended for a CodeRun names only that CodeRun, and
    rests on what it rested on.
    """

    return entry.reads or latest_reads(
        tuple(
            read
            for reference in entry.sources
            if (settled := _settlement(state, reference)) is not None
            for read in _settled_reads(state, settled)
        )
    )


def _settled_reads(
    state: ContextState, settled: CodeRunSettlement
) -> tuple[SourceRead, ...]:
    """What one CodeRun read, and the instructions it ran under."""

    claim = settled.claim
    return (
        *code_run_reads(state, (claim.claim_id,)),
        instructions_read(state, claim.goal_revision),
    )


def _entry(state: ContextState, entry_id: str) -> ContextEntry | None:
    sections = state.context_sections
    staged = sections.head.maintenance
    lists = (
        (sections.standing, sections.history, sections.tail)
        if staged is None
        else (staged.standing, staged.history, staged.tail, sections.tail)
    )
    return next((item for rows in lists for item in rows if item.id == entry_id), None)


def cited_reads(
    state: ContextState, reference: str, claim: CodeRunClaim
) -> tuple[SourceRead, ...]:
    """The versions one reference rests on, empty when none was recorded."""

    if reference == instructions_entry(state.record).id:
        return (instructions_read(state, claim.goal_revision),)
    if is_path(reference) or is_url(reference):
        return latest_read_of(state, reference, claim_id=claim.claim_id)
    settled = _settlement(state, reference)
    if settled is not None:
        return _settled_reads(state, settled)
    entry = _entry(state, reference)
    if entry is not None:
        return entry_reads(state, entry)
    item = state.work.get(WorkItemId(reference))
    if item is not None:
        return item.sources
    operation = state.operations.get(OperationId(reference))
    return operation.sources if isinstance(operation, NativeOperationRecord) else ()


def required_reads(
    state: ContextState, reference: str, claim: CodeRunClaim
) -> tuple[SourceRead, ...]:
    """The comparable versions a call rests on; refuse one nothing can check."""

    reads = cited_reads(state, reference, claim)
    unversioned = next((read.source for read in reads if read.version is None), None)
    if unversioned is not None:
        raise SourceNotRecorded(
            reference,
            f"No version of {unversioned} was recorded, so {reference} cannot be "
            "checked; nothing was done. Read what you need again and decide on "
            "what it says now.",
        )
    if reads or _immutable(state, reference):
        return reads
    raise SourceNotRecorded(
        reference,
        f"No read of {reference} is recorded, so it cannot be checked; nothing was "
        "done. Read the source in this code, or name what did read it.",
    )


def _immutable(state: ContextState, reference: str) -> bool:
    """Whether a reference rests only on messages, which never change."""

    if message_by_id(state.communication, MessageId(reference)) is not None:
        return True
    entry = _entry(state, reference)
    return (
        entry is not None
        and bool(entry.sources)
        and all(
            message_by_id(state.communication, MessageId(source)) is not None
            or _settlement(state, source) is not None
            for source in entry.sources
        )
    )


def reader_of(state: ContextState, read: SourceRead) -> CodeRunId | None:
    """The CodeRun that recorded one read, whose record the Agent can page."""

    for settled in reversed(state.code_runs.settled):
        for operation in state.operations.of_code_run(settled.claim.claim_id):
            if (
                isinstance(operation, NativeOperationRecord)
                and read in operation.sources
            ):
                return settled.claim.code_run_id
    return None


def maintained_entries(sections: ContextSections) -> tuple[ContextEntry, ...]:
    """The entries a Maintenance inference edits, without the code it ran."""

    staged = sections.head.maintenance
    source = sections if staged is None else staged
    return tuple(
        entry
        for entry in (*source.standing, *source.history, *source.tail)
        if entry.kind != "code"
    )


__all__ = [
    "SourceNotRecorded",
    "cited_reads",
    "code_run_reads",
    "current_revision",
    "entry_reads",
    "inference_claims",
    "instructions_read",
    "is_path",
    "is_url",
    "latest_read_of",
    "maintained_entries",
    "reader_of",
    "required_reads",
]
