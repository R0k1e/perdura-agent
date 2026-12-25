"""The one derivation of the finally failed Run a person is shown.

The Dashboard and workspace reclaim ask this function instead of reading a
Run phase themselves.
"""

from perdura.abi.context import ContextLifecycle
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.inference_reading import historical_runs
from perdura.kernel.context.state import ContextState


def latest_inference(state: ContextState) -> InferenceAdmission | None:
    return next(
        (
            item
            for item in reversed(state.code_runs.admissions)
            if item.lifecycle is not None
        ),
        None,
    )


def inference_needing_attention(state: ContextState) -> InferenceAdmission | None:
    latest = latest_inference(state)
    runs = historical_runs(state)
    run = runs[-1] if runs else None
    if (
        latest is None
        or latest.lifecycle is None
        or latest.lifecycle.phase is not InferencePhase.FAILED
        or state.record.lifecycle is ContextLifecycle.CLOSED
        or (
            run is not None
            and run.admitted_at is not None
            and run.admitted_at > latest.admitted_at
        )
    ):
        return None
    return latest


__all__ = ["inference_needing_attention", "latest_inference"]
