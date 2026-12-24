"""The CodeRuns of a Context that ended, as its history and its search show them.

Their rows say how each one ended. Only the fact of its submission holds the
code of one the native runtime ran; the archive holds that of a released build.
"""

from typing import NamedTuple

from perdura.abi.json import JsonObject
from perdura.app.context_execution_port import ContextExecutionMessages
from perdura.kernel.context.archived_code_run import ArchivedCodeRun
from perdura.kernel.context.code_run_definitions import CodeRunSubmitted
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
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import ContextId, MessageId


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


async def read_code_run_submission(
    messages: ContextExecutionMessages, context_id: ContextId, record: CodeRunRecord
) -> CodeRunSubmitted:
    submitted = await messages.get_message(context_id, record.submitted_message_id)
    source = None if submitted is None else submitted[2].data
    if (
        not isinstance(source, CodeRunSubmitted)
        or source.context_id != context_id
        or source.code_run_id != record.code_run_id
    ):
        raise LookupError("Execution history is missing its exact CodeRun source")
    return source


def code_run_history_item(source: CodeRunSubmitted, ended: EndedCodeRun) -> JsonObject:
    return {
        "code_run_id": source.code_run_id,
        "source_message_id": ended.record.submitted_message_id,
        "terminal_message_id": ended.terminal_id,
        "code": source.canonical_code,
        "result": ended.outcome.value_excerpt,
        "error": ended.outcome.detail or None,
        "status": ended.outcome.outcome.value,
    }


__all__ = [
    "EndedCodeRun",
    "code_run_history_item",
    "ended_code_run",
    "read_code_run_submission",
]
