"""Every program a Context ran, as one sequence of CodeRuns.

A CodeRun reads its stored record. An execution recorded as a Step reads
through `perdura.app.step_code_runs`, the only module that knows Steps here;
removing the Step executor removes that module and each branch on `fact.step`.
"""

from __future__ import annotations

from collections.abc import Sequence

from perdura.abi.execution.syscall import OperationRecord
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.step_code_runs import (
    find_step_fact,
    step_fact,
    step_number,
    work_item_step_facts,
)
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
    code_run_public_execution_id,
)
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.legacy.steps import StepProjection
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import InferenceAddress, RunId, WorkItemId

type CodeRunSource = StepProjection | CodeRunRecord

_SOURCES: DerivedIndex[ContextState, tuple[CodeRunSource, ...]] = DerivedIndex()


def code_run_sources(state: ContextState) -> Sequence[CodeRunSource]:
    """Every execution by number, without projecting one.

    The upgrade made each Step a released build ran a CodeRun record, so a
    Context opens with CodeRuns only; a complete state built with Steps, which
    no store holds any more, still lists them in their place.
    """

    records = state.code_runs.records
    if isinstance(state, CurrentContextState):
        return records
    steps = legacy_steps.retained_steps(state)
    if not steps:
        return records
    if not records:
        return steps

    def build() -> tuple[CodeRunSource, ...]:
        if len(steps) <= records[0].seq:
            return (*steps, *records)
        numbered = [(step_number(state, step.seq), step) for step in steps]
        merged: list[tuple[int, CodeRunSource]] = [
            *numbered,
            *((record.seq, record) for record in records),
        ]
        return tuple(source for _, source in sorted(merged, key=lambda item: item[0]))

    return _SOURCES.of(state, build)


def source_number(state: ContextState, source: CodeRunSource) -> int:
    if isinstance(source, StepProjection):
        return step_number(state, source.seq)
    return source.seq


def code_run_fact(state: ContextState, source: CodeRunSource) -> CodeRunFact:
    if isinstance(source, StepProjection):
        return step_fact(state, source)
    return _recorded_fact(state, source)


def code_run_facts(state: ContextState) -> tuple[CodeRunFact, ...]:
    return tuple(code_run_fact(state, source) for source in code_run_sources(state))


def code_run_count(state: ContextState) -> int:
    return int(legacy_steps.next_step_seq(state)) + len(state.code_runs.records)


def find_code_run(state: ContextState, code_run_id: str) -> CodeRunFact | None:
    record = state.code_runs.record(CodeRunId(code_run_id))
    if record is not None:
        return _recorded_fact(state, record)
    return find_step_fact(state, code_run_id)


def require_code_run(state: ContextState, code_run_id: str) -> CodeRunFact:
    fact = find_code_run(state, code_run_id)
    if fact is None:
        raise LookupError(
            f"CodeRun {code_run_id} is absent from Context {state.record.context_id}"
        )
    return fact


def inference_code_runs(
    state: ContextState, inference_id: InferenceAddress | RunId
) -> tuple[CodeRunFact, ...]:
    """The CodeRuns one Inference submitted, by number."""

    admission = state.code_runs.inference_for_public_id(inference_id)
    if admission is None or admission.lifecycle is None:
        run = run_by_id(state, RunId(str(inference_id)))
    else:
        run = None
    if run is not None and run.step_ids:
        return tuple(
            step_fact(state, step)
            for step in legacy_steps.steps_of(state, RunId(str(inference_id)))
        )
    if admission is None:
        records = state.code_runs.records_of(inference_id)
    elif admission.origin.run_id is not None:
        # The Steps of a released Run: one whose model was never asked has
        # no turn, and is still one of the Run's CodeRuns.
        operation_id = admission.origin.operation_id
        records = tuple(
            record
            for record in state.code_runs.records
            if record.inference_id == operation_id
        )
    else:
        records = state.code_runs.records_for_inference(admission.origin.operation_id)
    return tuple(_recorded_fact(state, record) for record in records)


def current_code_runs(state: ContextState) -> tuple[CodeRunFact, ...]:
    """The CodeRuns a current view needs, without the Step history.

    Every CodeRun's record is current state; of the Steps only the ones the
    Context keeps current are read.
    """

    facts = [
        *(step_fact(state, step) for step in legacy_steps.current_steps(state)),
        *(_recorded_fact(state, record) for record in state.code_runs.records),
    ]
    return tuple(sorted(facts, key=lambda fact: fact.number))


def work_item_code_runs(
    state: ContextState,
) -> dict[WorkItemId, tuple[CodeRunFact, ...]]:
    """The CodeRuns that served each WorkItem, by number."""

    served: dict[WorkItemId, list[CodeRunFact]] = work_item_step_facts(state)
    for record in state.code_runs.records:
        identities = served_work_item_ids(state, record)
        if identities:
            fact = _recorded_fact(state, record)
            for identity in identities:
                served.setdefault(identity, []).append(fact)
    return {
        identity: tuple(sorted(facts, key=lambda fact: fact.number))
        for identity, facts in served.items()
    }


def code_run_operations(
    state: ContextState, fact: CodeRunFact
) -> tuple[OperationRecord, ...]:
    """The ledger entries one CodeRun committed, in request order."""

    if fact.step is not None:
        return state.operations.originated_by_step(fact.step.step_id)
    if fact.claim_id is None:
        return ()
    return state.operations.of_code_run(fact.claim_id)


def _recorded_fact(state: ContextState, record: CodeRunRecord) -> CodeRunFact:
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
    "code_run_count",
    "code_run_fact",
    "code_run_facts",
    "code_run_operations",
    "code_run_sources",
    "current_code_runs",
    "find_code_run",
    "inference_code_runs",
    "require_code_run",
    "source_number",
    "work_item_code_runs",
]
