"""What the public phase of an Inference says, as tests wait for it."""

from perdura.abi.execution.run_phase import RunPhase

SETTLED_PHASES = frozenset(
    {
        RunPhase.SUCCEEDED,
        RunPhase.FAILED,
        RunPhase.CANCELLED,
        RunPhase.WAITING,
        RunPhase.PAUSED,
    }
)
WORKING_PHASES = frozenset(
    {RunPhase.QUEUED, RunPhase.RUNNING, RunPhase.PAUSING, RunPhase.CANCELLING}
)

__all__ = ["SETTLED_PHASES", "WORKING_PHASES"]
