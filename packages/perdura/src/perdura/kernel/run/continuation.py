"""Process-local continuation ownership for one committed Run attempt."""

from dataclasses import dataclass

from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.messaging.command import Command
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId, OccurredAt, RunId


@dataclass(frozen=True)
class RunContinuation:
    command: Command
    context_id: ContextId
    run_id: RunId
    attempt: AttemptOrdinal
    occurred_at: OccurredAt


def required_attempt(run: RunRecord) -> AttemptOrdinal:
    if run.attempt is None:
        raise ValueError("Run continuation requires its actual admitted attempt")
    return run.attempt
