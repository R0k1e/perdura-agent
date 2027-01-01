"""The CodeRuns of a Context that have not settled.

The record of a CodeRun says whether it has settled, and a lookup holds those
that have not. So each answer costs what is open, however much code has ended.
"""

from __future__ import annotations

from collections.abc import Mapping

from perdura.kernel.context.code_run_state import CodeRunId, CodeRunSubmission
from perdura.kernel.context.rows import CODE_RUN, CODE_RUN_RECORD
from perdura.kernel.messaging.rows import RowReader


def open_code_runs(rows: RowReader) -> tuple[CodeRunSubmission, ...]:
    """Every CodeRun that has not settled, in the order they were submitted."""

    return tuple(
        submission
        for record in rows.where(CODE_RUN_RECORD, *CODE_RUN_RECORD.unfinished)
        if (submission := rows.get(CODE_RUN, str(record.code_run_id))) is not None
    )


def open_code_run(rows: RowReader, code_run_id: CodeRunId) -> CodeRunSubmission | None:
    """This CodeRun, or None when it has settled or there is none."""

    record = rows.get(CODE_RUN_RECORD, str(code_run_id))
    if record is None or record.settled_at is not None:
        return None
    return rows.get(CODE_RUN, str(code_run_id))


def cancel_reasons(rows: RowReader) -> Mapping[CodeRunId, str]:
    """Why each CodeRun that has not settled was asked to stop, if it was."""

    return {
        record.code_run_id: record.cancel_reason
        for record in rows.where(CODE_RUN_RECORD, *CODE_RUN_RECORD.unfinished)
        if record.cancel_reason is not None
    }


def has_open_code(rows: RowReader) -> bool:
    """Whether any CodeRun has not settled. It reads no row."""

    return bool(rows.count(CODE_RUN_RECORD, *CODE_RUN_RECORD.unfinished))


__all__ = ["cancel_reasons", "has_open_code", "open_code_run", "open_code_runs"]
