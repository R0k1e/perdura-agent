"""Reads of the retired Runs a Context's state keeps."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.kernel.run.models import RunNameEntry
from perdura.kernel.run.name_record import RunNameRecord
from perdura.primitive.identities import OperationId, RunId

if TYPE_CHECKING:
    from perdura.kernel.context.conversation import RunCommunicationOrigin
    from perdura.kernel.context.state import ContextState
    from perdura.kernel.run.models import (
        RunInvocation,
        RunRecord,
    )


def retained_runs(state: ContextState) -> tuple[RunRecord, ...]:
    """Every retired Run of the Context, in the order it was admitted."""

    return state.runs


def latest_run(state: ContextState) -> RunRecord | None:
    """The Run admitted last, if the Context has any."""

    runs = state.runs
    return runs[-1] if runs else None


def run_at(state: ContextState, position: int) -> RunRecord:
    """The Run at a position `run_position` answered."""

    return state.runs[position]


def run_names(state: ContextState) -> tuple[RunNameEntry, ...]:
    """Every name a released build recorded for a Run, by the Inference it became."""

    return tuple(
        RunNameEntry(run_id=admission.origin.run_id, record=admission.name)
        for admission in state.code_runs.admissions
        if admission.name is not None and admission.origin.run_id is not None
    )


def run_position(state: ContextState, run_id: RunId) -> int | None:
    return state.execution_index().runs.get(run_id)


def run_unless_converted(state: ContextState, run_id: RunId) -> RunRecord | None:
    """The Run, or None when the upgrade made it an Inference, which has ended.

    Raises when the Context has neither.
    """

    if state.code_runs.admission_for_legacy_run(run_id) is not None:
        return None
    return run_by_id(state, run_id)


def run_by_id(state: ContextState, run_id: RunId) -> RunRecord:
    position = run_position(state, run_id)
    if position is None:
        raise ValueError(f"Run is absent: {run_id}")
    return state.runs[position]


def original_invocation(state: ContextState, run: RunRecord) -> RunInvocation:
    """The invocation whose input a Run answers: its own, or what it recovers."""

    invocation = run.invocation
    while invocation.recovery_of is not None:
        invocation = run_by_id(state, invocation.recovery_of).invocation
    return invocation


def run_for_operation(
    state: ContextState, operation_id: OperationId
) -> RunRecord | None:
    position = state.execution_index().run_operations.get(operation_id)
    return None if position is None else state.runs[position]


def conversation_origin_run(
    state: ContextState, origin: RunCommunicationOrigin
) -> RunRecord | None:
    """The latest Run admitted to answer this conversation origin."""

    position = state.execution_index().run_origins.get(origin)
    return None if position is None else state.runs[position]


def open_runs(state: ContextState) -> tuple[RunRecord, ...]:
    index = state.execution_index()
    return tuple(state.runs[position] for position in sorted(index.open_runs.values()))


def recorded_name(state: ContextState, run_id: RunId) -> RunNameRecord | None:
    admission = state.code_runs.admission_for_legacy_run(run_id)
    return None if admission is None else admission.name


__all__ = [
    "conversation_origin_run",
    "latest_run",
    "open_runs",
    "original_invocation",
    "recorded_name",
    "retained_runs",
    "run_at",
    "run_by_id",
    "run_for_operation",
    "run_names",
    "run_position",
    "run_unless_converted",
]
