"""The one question of whether a failed Run is final or still owed a recovery."""

from __future__ import annotations

from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.run.maintenance_round import is_idle_maintenance
from perdura.kernel.run.models import RunRecord


def awaits_system_recovery(run: RunRecord) -> bool:
    """Whether the runtime will replace this failed Run's attempt by itself.

    A Run is owed a replacement exactly when its *sandbox* failed, which is why
    FAILED with ``SANDBOX_FAILED`` is the only state that qualifies: a Run that
    was cancelled, succeeded, or is still running was not stopped by the thing a
    replacement answers, and a Run that never started has no attempt to
    replace. The ceiling the Run was admitted under is counted across attempts
    through ``RunRecord.system_recovery_restarts``, because a replacement is
    exactly what resets a per-attempt count.
    """

    error = run.error
    return (
        run.phase is RunPhase.FAILED
        or (run.phase is RunPhase.PAUSING and run.pause_requested)
    ) and (
        not is_idle_maintenance(run.invocation)
        and error is not None
        and error.category is ErrorCategory.SANDBOX_FAILED
        and run.attempt is not None
        and run.system_recovery_restarts < run.system_recovery_ceiling
    )


def run_finally_failed(run: RunRecord) -> bool:
    """Whether this Run failed and nothing will replace it by itself.

    The recovery continuation, the attention a failed Run needs and every reader
    that reports a failure as the work's end ask this one question.
    """

    return run.phase is RunPhase.FAILED and not awaits_system_recovery(run)


__all__ = ["awaits_system_recovery", "run_finally_failed"]
