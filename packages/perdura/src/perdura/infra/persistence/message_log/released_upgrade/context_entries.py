"""Give a released Agent the context it had: its messages and the work it did.

A released build rebuilt a prompt from Messages and Steps each time. This build
keeps what the model reads as entries, which grow by one with each fact. The
upgrade writes the entries of everything before it once: each Message, and the
code of each former Step with how it ended, as new code leaves them. Only a
summary the release stored stands for Steps, for those it covers: a released
Maintenance tidied names and a failed compaction changed nothing.
An entry says how a call ended and never its result, so a result body the
store lost does not keep its Agent from opening.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Mapping, Sequence

from perdura.abi.execution.syscall import OperationOutcome, SyscallName
from perdura.kernel.context.archived_code_run import (
    ArchivedCodeRun,
    ArchivedCodeRunStatus,
)
from perdura.kernel.context.code_run_state import (
    CodeRunOperationSummary,
    CodeRunRecord,
    CodeRunSettlement,
)
from perdura.kernel.context.context_sections import (
    ENTRY_SOURCE_LIMIT,
    ENTRY_TEXT_CHARS,
    ContextEntry,
    ContextSectionsHead,
    ContextSegment,
    MessageEntry,
    StoredContextEntry,
    context_entry_id,
)
from perdura.kernel.context.context_tail import settlement_entry
from perdura.kernel.context.message_entry import message_reference
from perdura.kernel.context.rows import (
    CODE_RUN_ARCHIVE,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    MESSAGE,
    ContextTransaction,
)
from perdura.kernel.context.stored_entries import entry_of_code
from perdura.kernel.context.submitted_code import TitledCode
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import MessageId, OccurredAt

from .called_with import called_with

type _Timed = tuple[OccurredAt, ContextEntry]
type _Work = tuple[CodeRunRecord, ArchivedCodeRun]
# The calls of each code, by the claim it ran under.
type CallsByClaim = Mapping[MessageId, Sequence[NativeOperationRecord]]


def _operation_summaries(
    calls: CallsByClaim, record: CodeRunRecord
) -> tuple[CodeRunOperationSummary, ...]:
    """What each call of the code came to, the Runtime's own left out.

    One call may be several operations; they say the same thing once.
    """

    if record.claim_id is None:
        return ()
    summaries: dict[tuple[str, str, str | None], CodeRunOperationSummary] = {}
    for operation in calls.get(record.claim_id, ()):
        request = operation.request
        if (
            request.tool_name is None
            and operation.outcome is OperationOutcome.SUCCEEDED
        ):
            continue
        name = request.tool_name or request.name
        call = request.invocation_key or str(operation.operation_id)
        summaries.setdefault(
            (call, name, operation.outcome),
            CodeRunOperationSummary(
                operation_id=operation.operation_id,
                name=SyscallName(name),
                outcome=operation.outcome,
                certainty=operation.certainty,
            ),
        )
    return tuple(summaries.values())


def _entries_of(
    settled: CodeRunSettlement, record: CodeRunRecord, kept: ArchivedCodeRun
) -> Iterator[_Timed]:
    """The code of one former Step and how it ended, each at its time."""

    if kept.code is None and kept.status is ArchivedCodeRunStatus.INTERRUPTED:
        # It was cut off before the model answered: there is nothing to know.
        return
    if kept.code is not None:
        yield (
            record.submitted_at,
            entry_of_code(record.code_run_id, TitledCode(record.title, kept.code)),
        )
    yield record.settled_at or record.submitted_at, settlement_entry(settled)


def _summary(work: tuple[_Work, ...]) -> ContextEntry | None:
    """The summary that had replaced the earlier Steps."""

    covering = [index for index, (_, kept) in enumerate(work) if kept.history_summary]
    if not covering:
        return None
    record, kept = work[covering[-1]]
    covered = [str(each.code_run_id) for each, _ in work[: covering[-1] + 1]]
    return ContextEntry(
        id=context_entry_id("seed", "steps", str(record.seq)),
        kind="history",
        text=f"Steps 0 to {record.seq}, summarized:\n{kept.history_summary}"[
            :ENTRY_TEXT_CHARS
        ],
        sources=tuple(covered[-ENTRY_SOURCE_LIMIT:]),
    )


def _in_time_order(
    messages: list[tuple[OccurredAt, MessageEntry]], worked: list[_Timed]
) -> Iterator[ContextEntry | MessageEntry]:
    """The messages in their own order, each entry of work before the first later one."""

    waiting = iter(sorted(worked, key=lambda item: item[0]))
    following = next(waiting, None)
    for at, entry in messages:
        while following is not None and following[0] < at:
            yield following[1]
            following = next(waiting, None)
        yield entry
    while following is not None:
        yield following[1]
        following = next(waiting, None)


def write_context_entries(
    tx: ContextTransaction, calls: CallsByClaim, connection: sqlite3.Connection
) -> None:
    """Write the entries of a Context whose other rows are written."""

    archive = {kept.code_run_id: kept for kept in tx.all(CODE_RUN_ARCHIVE)}
    work = tuple(
        (record, archive[str(record.code_run_id)])
        for record in sorted(tx.all(CODE_RUN_RECORD), key=lambda item: item.seq)
        if str(record.code_run_id) in archive
    )
    settled = {
        str(end.claim.code_run_id): end.model_copy(
            update={"operations": _operation_summaries(calls, record)}
        )
        for record, _kept in work
        if (end := tx.get(CODE_RUN_SETTLEMENT, str(record.code_run_id))) is not None
    }
    tx.put(*settled.values())
    summarized = _summary(work)
    covered = max(
        (record.seq for record, kept in work if kept.history_summary), default=-1
    )
    worked = [
        (at, entry)
        for record, kept in work
        if record.seq > covered
        for at, entry in _entries_of(settled[str(record.code_run_id)], record, kept)
    ]
    context = tx.context
    messages = [
        (posted.occurred_at, message_reference(context, posted))
        for posted in tx.all(MESSAGE)
    ]
    entries = tuple(_in_time_order(messages, worked))
    starts = {str(record.code_run_id) for record, _ in work if record.seq > covered}
    steps = []
    for number, entry in enumerate(entries, 1):
        if (
            isinstance(entry, ContextEntry)
            and entry.sources
            and entry.sources[0] in starts
        ):
            steps.append(number)
            starts.remove(entry.sources[0])
    tx.put(
        ContextSectionsHead(
            version=len(entries),
            seeded=True,
            steps=tuple(steps),
            step_start=len(entries) + 1,
        )
    )
    called = called_with(connection, version=len(entries))
    if called is not None:
        tx.put(
            StoredContextEntry(segment=ContextSegment.STANDING, order=0, entry=called)
        )
    if summarized is not None:
        tx.put(
            StoredContextEntry(
                segment=ContextSegment.HISTORY, order=0, entry=summarized
            )
        )
    tx.put(
        *(
            StoredContextEntry(
                segment=ContextSegment.TAIL,
                order=order,
                entry=entry.model_copy(update={"version": order + 1}),
            )
            for order, entry in enumerate(entries)
        )
    )


__all__ = ["CallsByClaim", "write_context_entries"]
