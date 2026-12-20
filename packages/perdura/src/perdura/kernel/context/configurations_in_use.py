"""Which stored Run configurations a Context opens with.

The number of ended Runs only grows, so their configurations stay stored until
something asks for one of them.
"""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.current_state_contracts import CONTEXT_RUN
from perdura.kernel.messaging.actor_current_state import ActorStateStoredRecord
from perdura.kernel.run.configuration_storage import RunConfigurationRef
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from pydantic import BaseModel, ConfigDict


class _RunHead(BaseModel):
    """The few facts of a stored Run this choice needs."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    phase: RunPhase
    configuration_ref: RunConfigurationRef


def configurations_in_use(records: Iterable[ActorStateStoredRecord]) -> frozenset[str]:
    """The digests of the configurations of the unfinished Runs."""

    runs = (
        _RunHead.model_validate_json(record.payload_json)
        for record in records
        if record.partition is CONTEXT_RUN.partition
    )
    return frozenset(
        run.configuration_ref.sha256
        for run in runs
        if run.phase not in SETTLED_RUN_PHASES
    )


__all__ = ["configurations_in_use"]
