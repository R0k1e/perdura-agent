"""The programs a Context ran, read from its rows."""

from __future__ import annotations

from perdura.app.code_run_fact import CodeRunFact
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunId,
    DashboardCodeRunOrigin,
    DashboardCodeRunStatus,
)
from perdura.kernel.context.archived_code_run import (
    ArchivedCodeRun,
    ArchivedCodeRunFigures,
)
from perdura.kernel.context.code_run_state import (
    CodeRunFigures,
    CodeRunRecord,
    CodeRunSettlement,
    InferenceAdmission,
    code_run_public_execution_id,
)
from perdura.kernel.context.rows import (
    CODE_RUN_ARCHIVE,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    INFERENCE,
    OPERATION,
    TURN,
    context_of,
)
from perdura.kernel.messaging.message_log import StoredRowInvalid
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import InferenceAddress, RunId, WorkItemId


def find_code_run(rows: RowReader, code_run_id: str) -> CodeRunFact | None:
    record = rows.get(CODE_RUN_RECORD, code_run_id)
    return None if record is None else listed_code_run_fact(rows, record)


def require_code_run(rows: RowReader, code_run_id: str) -> CodeRunFact:
    record = rows.get(CODE_RUN_RECORD, code_run_id)
    if record is None:
        raise LookupError(
            f"CodeRun {code_run_id} is absent from Context {context_of(rows).context_id}"
        )
    return code_run_fact(rows, record)


def require_inference(
    rows: RowReader, inference_id: InferenceAddress | RunId
) -> InferenceAdmission:
    """An Inference by its own id, or by that of the Run it was before the upgrade."""

    admission = rows.get(INFERENCE, str(inference_id))
    if admission is None:
        admission = next(
            iter(rows.where(INFERENCE, "legacy_run", str(inference_id))), None
        )
    if admission is None:
        raise ValueError(f"Inference is absent: {inference_id}")
    return admission


def code_run_figures(
    rows: RowReader, work_item_id: WorkItemId | None
) -> tuple[CodeRunFigures, ...]:
    """The CodeRuns that served one WorkItem, or every one, by number."""

    return tuple(
        sorted(
            (
                run
                for run in rows.figures(CODE_RUN_RECORD, CodeRunFigures)
                if work_item_id is None or work_item_id in run.work_item_ids
            ),
            key=lambda run: run.seq,
        )
    )


def code_run_operations(
    rows: RowReader, fact: CodeRunFact
) -> tuple[NativeOperationRecord, ...]:
    """The ledger entries one CodeRun committed, in request order."""

    if fact.claim_id is None:
        return ()
    return rows.where(OPERATION, "claim", str(fact.claim_id))


def code_ms(
    record: CodeRunRecord | CodeRunFigures,
    archived: ArchivedCodeRun | ArchivedCodeRunFigures | None,
) -> int | None:
    """How long a CodeRun's code took, or None when nothing measured it.

    A CodeRun a released build ran states it in its archive: the start and end
    the upgrade gave it are not a measurement.
    """

    if archived is not None:
        return None if archived.execution_ms is None else round(archived.execution_ms)
    if record.started_at is None or record.settled_at is None:
        return None
    return max(0, round((record.settled_at - record.started_at) * 1000))


def code_run_fact(rows: RowReader, record: CodeRunRecord) -> CodeRunFact:
    settlement = rows.get(CODE_RUN_SETTLEMENT, str(record.code_run_id))
    if settlement is not None:
        status = DashboardCodeRunStatus(settlement.outcome.value)
    elif record.claim_id is None:
        status = DashboardCodeRunStatus.QUEUED
    else:
        status = DashboardCodeRunStatus.RUNNING
    error = None if settlement is None else _settlement_error(settlement)
    return _fact(rows, record, status, error, settlement)


def listed_code_run_fact(rows: RowReader, record: CodeRunRecord) -> CodeRunFact:
    """One CodeRun among others: a damaged settlement marks it as unreadable."""

    try:
        return code_run_fact(rows, record)
    except StoredRowInvalid as damage:
        if damage.kind != CODE_RUN_SETTLEMENT.name:
            raise
        return _fact(rows, record, DashboardCodeRunStatus.UNREADABLE, str(damage), None)


def _fact(
    rows: RowReader,
    record: CodeRunRecord,
    status: DashboardCodeRunStatus,
    error: str | None,
    settlement: CodeRunSettlement | None,
) -> CodeRunFact:
    return CodeRunFact(
        context_id=context_of(rows).context_id,
        code_run_id=DashboardCodeRunId(str(record.code_run_id)),
        number=record.seq,
        inference_id=code_run_public_execution_id(record),
        origin=DashboardCodeRunOrigin(record.origin.value),
        title=record.title,
        status=status,
        submitted_message_id=record.submitted_message_id,
        submitted_at=record.submitted_at,
        started_at=record.started_at,
        settled_message_id=record.settled_message_id,
        settled_at=record.settled_at,
        work_item_ids=record.work_item_ids,
        error=error,
        execution_ms=code_ms(
            record, rows.get(CODE_RUN_ARCHIVE, str(record.code_run_id))
        ),
        subscription_id=record.subscription_id,
        unreadable=record.unreadable,
        claim_id=record.claim_id,
        settlement=settlement,
        turn=None
        if record.turn_message_id is None
        else rows.get(TURN, str(record.turn_message_id)),
        head_call=record.head_call,
        namespace_change_counts=record.namespace_change_counts,
        released_step=record.run_id is not None,
    )


def _settlement_error(settlement: CodeRunSettlement) -> str | None:
    if DashboardCodeRunStatus(settlement.outcome.value) in {
        DashboardCodeRunStatus.SUCCEEDED,
        DashboardCodeRunStatus.NEEDS_DECISION,
    }:
        return None
    return settlement.detail.strip() or settlement.exception_type


__all__ = [
    "code_ms",
    "code_run_fact",
    "code_run_figures",
    "code_run_operations",
    "find_code_run",
    "listed_code_run_fact",
    "require_code_run",
    "require_inference",
]
