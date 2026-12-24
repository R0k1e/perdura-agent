"""Every program a Context ran, as one sequence of CodeRuns."""

from __future__ import annotations

from perdura.abi.execution.syscall import OperationRecord
from perdura.app.code_run_fact import CodeRunFact
from perdura.contracts.dashboard.code_runs import (
    DashboardCodeRunId,
    DashboardCodeRunOrigin,
    DashboardCodeRunStatus,
)
from perdura.kernel.context.code_run_definitions import served_work_item_ids
from perdura.kernel.context.code_run_state import (
    CodeRunId,
    CodeRunRecord,
    CodeRunSettlement,
    InferenceAdmission,
    code_run_public_execution_id,
)
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import InferenceAddress, RunId, WorkItemId


def code_run_facts(state: ContextState) -> tuple[CodeRunFact, ...]:
    return tuple(code_run_fact(state, record) for record in state.code_runs.records)


def find_code_run(state: ContextState, code_run_id: str) -> CodeRunFact | None:
    record = state.code_runs.record(CodeRunId(code_run_id))
    return None if record is None else code_run_fact(state, record)


def require_code_run(state: ContextState, code_run_id: str) -> CodeRunFact:
    fact = find_code_run(state, code_run_id)
    if fact is None:
        raise LookupError(
            f"CodeRun {code_run_id} is absent from Context {state.record.context_id}"
        )
    return fact


def require_inference(
    state: ContextState, inference_id: InferenceAddress | RunId
) -> InferenceAdmission:
    admission = state.code_runs.inference_for_public_id(inference_id)
    if admission is None:
        raise ValueError(f"Inference is absent: {inference_id}")
    return admission


def inference_code_runs(
    state: ContextState, inference_id: InferenceAddress | RunId
) -> tuple[CodeRunFact, ...]:
    """The CodeRuns one Inference submitted, by number."""

    origin = require_inference(state, inference_id).origin
    if origin.run_id is None:
        records = state.code_runs.records_for_inference(origin.operation_id)
    else:
        # The Steps of a released Run: one whose model was never asked has
        # no turn, and is still one of the Run's CodeRuns.
        records = tuple(
            record
            for record in state.code_runs.records
            if record.inference_id == origin.operation_id
        )
    return tuple(code_run_fact(state, record) for record in records)


def work_item_code_runs(
    state: ContextState,
) -> dict[WorkItemId, tuple[CodeRunFact, ...]]:
    """The CodeRuns that served each WorkItem, by number."""

    served: dict[WorkItemId, list[CodeRunFact]] = {}
    for record in state.code_runs.records:
        identities = served_work_item_ids(state, record)
        if identities:
            fact = code_run_fact(state, record)
            for identity in identities:
                served.setdefault(identity, []).append(fact)
    return {identity: tuple(facts) for identity, facts in served.items()}


def code_run_operations(
    state: ContextState, fact: CodeRunFact
) -> tuple[OperationRecord, ...]:
    """The ledger entries one CodeRun committed, in request order."""

    if fact.claim_id is None:
        return ()
    return state.operations.of_code_run(fact.claim_id)


def code_run_fact(state: ContextState, record: CodeRunRecord) -> CodeRunFact:
    settlement = state.code_runs.settlement(record.code_run_id)
    if settlement is not None:
        status = DashboardCodeRunStatus(settlement.outcome.value)
    elif record.claim_id is None:
        status = DashboardCodeRunStatus.QUEUED
    else:
        status = DashboardCodeRunStatus.RUNNING
    return CodeRunFact(
        context_id=state.record.context_id,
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
        work_item_ids=served_work_item_ids(state, record),
        error=None if settlement is None else _settlement_error(settlement),
        execution_ms=None
        if record.started_at is None or record.settled_at is None
        else max(0, round((record.settled_at - record.started_at) * 1000)),
        subscription_id=record.subscription_id,
        claim_id=record.claim_id,
        settlement=settlement,
        turn=None
        if record.turn_message_id is None
        else state.code_runs.turn(record.turn_message_id),
    )


def _settlement_error(settlement: CodeRunSettlement) -> str | None:
    if DashboardCodeRunStatus(settlement.outcome.value) in {
        DashboardCodeRunStatus.SUCCEEDED,
        DashboardCodeRunStatus.NEEDS_DECISION,
    }:
        return None
    return settlement.detail.strip() or settlement.exception_type


__all__ = [
    "code_run_fact",
    "code_run_facts",
    "code_run_operations",
    "find_code_run",
    "inference_code_runs",
    "require_code_run",
    "require_inference",
    "work_item_code_runs",
]
