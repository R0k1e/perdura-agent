"""The one derivation of the failed Inference a person is shown."""

from __future__ import annotations

from perdura.abi.context import ContextLifecycle
from perdura.kernel.context.code_run_state import InferenceAdmission, InferencePhase
from perdura.kernel.context.lost_inferences import newest_inference
from perdura.kernel.context.rows import context_of
from perdura.kernel.messaging.rows import RowReader


def failed_inference(rows: RowReader) -> InferenceAdmission | None:
    """The latest Inference when it failed in a Context still open to work.

    Nothing replaces such an Inference by itself, so the person is shown it. A
    closed Context's last failure is the person's or an ancestor's own doing. One
    whose row is damaged is not offered, nor any before it.
    """

    last = newest_inference(rows)
    return (
        last
        if isinstance(last, InferenceAdmission)
        and last.lifecycle is not None
        and last.lifecycle.phase is InferencePhase.FAILED
        and context_of(rows).lifecycle is not ContextLifecycle.CLOSED
        else None
    )


__all__ = ["failed_inference"]
