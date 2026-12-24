"""The one derivation of the finally failed Run a person is shown.

The Dashboard and workspace reclaim ask this function instead of reading a
Run phase themselves.
"""

from perdura.abi.context import ContextLifecycle
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.inference_reading import historical_runs
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.final_failure import run_finally_failed
from perdura.kernel.run.models import RunRecord


def run_needing_attention(state: ContextState) -> RunRecord | None:
    """The latest Run when it finally failed in a Context still open to work.

    Nothing replaces such a Run by itself, so the person is shown it. A
    closed Context's last failure is the person's or an ancestor's own doing.
    """

    runs = historical_runs(state)
    latest = runs[-1] if runs else None
    native = latest_inference(state)
    if native is not None and (
        latest is None
        or latest.admitted_at is None
        or native.admitted_at >= latest.admitted_at
    ):
        return None
    if (
        latest is None
        or not run_finally_failed(latest)
        or state.record.lifecycle is ContextLifecycle.CLOSED
    ):
        return None
    return latest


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


__all__ = ["inference_needing_attention", "latest_inference", "run_needing_attention"]
