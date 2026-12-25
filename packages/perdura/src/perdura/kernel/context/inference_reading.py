"""Read historical Runs and native Inferences through a common view vocabulary."""

from dataclasses import dataclass

from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import (
    InferenceAdmission,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy.runs import open_runs
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import InferenceAddress, OccurredAt


@dataclass(frozen=True)
class InferenceReadFacts:
    """Lifecycle evidence for native and retained historical execution views."""

    inference_id: InferenceAddress
    phase: RunPhase
    admitted_at: OccurredAt | None
    settled_at: OccurredAt | None
    error: RunFailure | None


def controlled_inference(state: ContextState) -> InferenceAdmission | None:
    """Resolve the actual native control target or its retained old alias."""
    identity = state.record.control_inference_id
    if identity is not None:
        admission = state.code_runs.inference_admission(identity)
        if admission is None:
            raise ValueError("Context control names an absent Inference")
        return admission
    retained = state.record.control_execution_id
    return (
        None if retained is None else state.code_runs.admission_for_legacy_run(retained)
    )


def historical_runs(state: ContextState) -> tuple[RunRecord, ...]:
    """Old Run rows whose lifecycle has no proven native Inference authority."""
    return tuple(
        run
        for run in legacy_runs.retained_runs(state)
        if (
            admission := state.code_runs.admission_for_legacy_run(run.invocation.run_id)
        )
        is None
        or admission.lifecycle is None
    )


def historical_open_runs(state: ContextState) -> tuple[RunRecord, ...]:
    # Only indexed open legacy executions still own their lifecycle.
    return tuple(
        run
        for run in open_runs(state)
        if (
            admission := state.code_runs.admission_for_legacy_run(run.invocation.run_id)
        )
        is None
        or admission.lifecycle is None
    )
