"""The CodeRuns of a Context that ended, as its history and its search show them.

Their rows say what each one ran and how it ended. The archive says it of one a
released build ran.
"""

from typing import NamedTuple

from perdura.abi.json import JsonObject
from perdura.kernel.context.archived_code_run import ArchivedCodeRun
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    CodeRunRecord,
    CodeRunSettlement,
)
from perdura.kernel.context.rows import (
    CODE_RUN_ARCHIVE,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
)
from perdura.kernel.context.submitted_code import readable_code_of
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import MessageId


class EndedCodeRun(NamedTuple):
    """One CodeRun that ended, and its archive if a released build ran it."""

    record: CodeRunRecord
    outcome: CodeRunSettlement
    archived: ArchivedCodeRun | None

    @property
    def terminal_id(self) -> MessageId:
        """The Message that ended it, which continues a page of history."""

        settled = self.record.settled_message_id
        if settled is None:
            raise LookupError("Execution history is missing a recorded CodeRun end")
        return settled


def ended_code_run(rows: RowReader, code_run_id: CodeRunId) -> EndedCodeRun | None:
    """One CodeRun by its id, None while it has not ended."""

    outcome = rows.get(CODE_RUN_SETTLEMENT, str(code_run_id))
    if outcome is None:
        return None
    record = rows.get(CODE_RUN_RECORD, str(code_run_id))
    if record is None:
        raise LookupError("Execution history is missing the record of a CodeRun")
    return EndedCodeRun(record, outcome, rows.get(CODE_RUN_ARCHIVE, str(code_run_id)))


class UnreadableCodeRun(NamedTuple):
    """A CodeRun one of whose rows is damaged, in its place among the others."""

    code_run_id: CodeRunId
    damage: StoredRowInvalid

    def item(self) -> JsonObject:
        return {"code_run_id": self.code_run_id, "unreadable": str(self.damage)}


def ended_or_unreadable(
    rows: RowReader, code_run_id: CodeRunId
) -> EndedCodeRun | UnreadableCodeRun | None:
    """One CodeRun as `ended_code_run` reads it, or which row of it is damaged."""

    try:
        return ended_code_run(rows, code_run_id)
    except StoredRowInvalid as damage:
        return UnreadableCodeRun(code_run_id, damage)


def _code(rows: RowReader, code_run_id: CodeRunId) -> JsonObject:
    code = readable_code_of(rows, code_run_id)
    if isinstance(code, StoredRowInvalid):
        return {"unreadable": str(code)}
    return {"code": code}


def code_run_history_item(rows: RowReader, ended: EndedCodeRun) -> JsonObject:
    """What one CodeRun ran and how it ended; damaged code is named instead."""

    return {
        "code_run_id": ended.record.code_run_id,
        "source_message_id": ended.record.submitted_message_id,
        "terminal_message_id": ended.terminal_id,
        **_code(rows, ended.record.code_run_id),
        "output": ended.outcome.stdout_tail,
        "result": ended.outcome.value_excerpt,
        "error": ended.outcome.detail or None,
        "status": ended.outcome.outcome.value,
    }


__all__ = [
    "EndedCodeRun",
    "UnreadableCodeRun",
    "code_run_history_item",
    "ended_code_run",
    "ended_or_unreadable",
]
