"""Give a released Agent the context it had: its messages and the work it did.

A released build rebuilt a prompt from Messages and Steps each time. This build
keeps what the model reads as entries, which grow by one with each fact. The
upgrade writes the entries of everything before it once: each Message, the code
of each former Step with how it ended, and the summary that had replaced older
Steps. Nothing reads the archive of a former Step for a prompt afterwards.
An entry says how a call ended and never its result, so a result body the
store lost does not keep its Agent from opening.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence

from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.kernel.context.archived_code_run import (
    ArchivedCodeRun,
    ArchivedCodeRunStatus,
)
from perdura.kernel.context.code_run_state import CodeRunOrigin, CodeRunRecord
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
from perdura.kernel.context.message_entry import message_reference
from perdura.kernel.context.rows import (
    CODE_RUN_ARCHIVE,
    CODE_RUN_RECORD,
    MESSAGE,
    ContextTransaction,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.syscall.interrupted_operation_recovery import (
    RUNTIME_INTERRUPTED_BEFORE_EXECUTION,
)
from perdura.primitive.identities import MessageId, OccurredAt

from .called_with import called_with

type _Timed = tuple[OccurredAt, ContextEntry]
type _Work = tuple[CodeRunRecord, ArchivedCodeRun]
# The calls of each code, by the claim it ran under.
type CallsByClaim = Mapping[MessageId, Sequence[NativeOperationRecord]]

_CODE = "code"
_SETTLEMENT = "settlement"
_INTERRUPTED = (
    "It stopped while its code ran: whether the rest ran or took effect is "
    "unknown, and it is not run again."
)


def _operation_line(operation: NativeOperationRecord) -> str:
    if operation.phase is OperationPhase.REQUEST_COMMITTED or (
        operation.error is not None
        and operation.error.code == RUNTIME_INTERRUPTED_BEFORE_EXECUTION
    ):
        outcome = "not started"
    else:
        outcome = (operation.outcome or OperationOutcome.OUTCOME_UNKNOWN).value
    return (
        f"operation {operation.request.tool_name or operation.request.name}: {outcome}"
    )


def _operation_lines(calls: CallsByClaim, record: CodeRunRecord) -> tuple[str, ...]:
    """What each call of the code came to, the Runtime's own left out.

    One call may be several operations; they say the same thing once.
    """

    if record.claim_id is None:
        return ()
    lines: dict[tuple[str, str], str] = {}
    for operation in calls.get(record.claim_id, ()):
        request = operation.request
        if (
            request.tool_name is None
            and operation.outcome is OperationOutcome.SUCCEEDED
        ):
            continue
        line = _operation_line(operation)
        call = request.invocation_key or str(operation.operation_id)
        lines.setdefault((call, line), line)
    return tuple(lines.values())


def _outcome_text(
    calls: CallsByClaim, record: CodeRunRecord, kept: ArchivedCodeRun
) -> str:
    lines: list[str] = []
    interrupted = kept.status is ArchivedCodeRunStatus.INTERRUPTED
    if interrupted:
        lines.append(f"Step {record.seq} interrupted")
        lines.append("None of its code ran." if kept.before_code else _INTERRUPTED)
    else:
        lines.append(f"Step {record.seq} {kept.status.value}")
    if kept.value is not None:
        lines.append(f"value: {kept.value}")
    if kept.stdout:
        lines.append(f"stdout:\n{kept.stdout}")
    if kept.error is not None and not interrupted:
        lines.append(kept.error.summary)
    lines.extend(_operation_lines(calls, record))
    return "\n".join(lines)


def _entries_of(
    calls: CallsByClaim, record: CodeRunRecord, kept: ArchivedCodeRun
) -> Iterator[_Timed]:
    """The code of one former Step and how it ended, each at its time."""

    if kept.code is None and kept.status is ArchivedCodeRunStatus.INTERRUPTED:
        # It was cut off before the model answered: there is nothing to know.
        return
    code_run_id = str(record.code_run_id)
    if kept.code is not None:
        head = f"Step {record.seq}"
        if record.title is not None:
            head += f" {json.dumps(record.title, ensure_ascii=False)}"
        yield (
            record.submitted_at,
            ContextEntry(
                id=context_entry_id("tail", _CODE, code_run_id),
                kind=_CODE,
                text=f"{head}\n{kept.code}"[:ENTRY_TEXT_CHARS],
                sources=(code_run_id,),
            ),
        )
    yield (
        record.settled_at or record.submitted_at,
        ContextEntry(
            id=context_entry_id("tail", _SETTLEMENT, code_run_id),
            kind=_SETTLEMENT,
            text=_outcome_text(calls, record, kept)[:ENTRY_TEXT_CHARS],
            sources=(code_run_id,),
        ),
    )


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
    summarized = _summary(work)
    # What an earlier summary or Maintenance covers is not told a second time.
    covered = max(
        (
            record.seq
            for record, kept in work
            if record.origin is CodeRunOrigin.MAINTENANCE or kept.history_summary
        ),
        default=-1,
    )
    version = 1 if work else 0
    worked = [
        (at, entry.model_copy(update={"version": version}))
        for record, kept in work
        if record.origin is CodeRunOrigin.INFERENCE and record.seq > covered
        for at, entry in _entries_of(calls, record, kept)
    ]
    context = tx.context
    messages = [
        (posted.occurred_at, message_reference(context, posted))
        for posted in tx.all(MESSAGE)
    ]
    tx.put(
        ContextSectionsHead(
            version=version,
            seeded=True,
            carried_steps=work[-1][0].seq + 1 if work else 0,
        )
    )
    called = called_with(connection, version=version)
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
            StoredContextEntry(segment=ContextSegment.TAIL, order=order, entry=entry)
            for order, entry in enumerate(_in_time_order(messages, worked))
        )
    )


__all__ = ["CallsByClaim", "write_context_entries"]
