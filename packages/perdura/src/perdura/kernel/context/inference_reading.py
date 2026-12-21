"""Read historical Runs and native Inferences through a common view vocabulary."""

from dataclasses import dataclass

from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import OccurredAt, RunId


@dataclass(frozen=True)
class InferenceReadFacts:
    """Lifecycle evidence for readers whose public identities predate native Inference."""

    run_id: RunId
    phase: RunPhase
    admitted_at: OccurredAt | None
    settled_at: OccurredAt | None
    error: RunFailure | None


def historical_runs(state: ContextState) -> tuple[RunRecord, ...]:
    """Old Run rows whose lifecycle has no proven native Inference authority."""
    return tuple(
        run
        for run in state.runs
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
        for run in state.open_runs()
        if (
            admission := state.code_runs.admission_for_legacy_run(run.invocation.run_id)
        )
        is None
        or admission.lifecycle is None
    )


def inference_read_facts(state: ContextState) -> tuple[InferenceReadFacts, ...]:
    facts = {
        run.invocation.run_id: InferenceReadFacts(
            run.invocation.run_id, run.phase, run.admitted_at, run.settled_at, run.error
        )
        for run in historical_runs(state)
    }
    for admission in state.code_runs.admissions:
        lifecycle = admission.lifecycle
        if lifecycle is not None:
            run_id = admission.origin.run_id
            facts[run_id] = InferenceReadFacts(
                run_id,
                RunPhase(lifecycle.phase.value),
                admission.admitted_at,
                lifecycle.settled_at,
                lifecycle.failure,
            )
    return tuple(
        sorted(
            facts.values(),
            key=lambda item: float("-inf")
            if item.admitted_at is None
            else item.admitted_at,
        )
    )
