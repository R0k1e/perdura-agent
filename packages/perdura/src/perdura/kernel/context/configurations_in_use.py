"""Which stored Run configurations a Context opens with.

The number of ended Runs only grows, so their configurations stay stored until
something asks for one of them.
"""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import InferenceLifecycle, InferencePhase
from perdura.kernel.context.current_state_contracts import (
    CONTEXT_INFERENCE_ADMISSION,
    CONTEXT_RUN,
)
from perdura.kernel.messaging.actor_current_state import ActorStateStoredRecord
from perdura.kernel.run.configuration_storage import RunConfigurationRef
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from pydantic import BaseModel, ConfigDict


class _RunHead(BaseModel):
    """The few facts of a stored Run this choice needs."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    phase: RunPhase
    configuration_ref: RunConfigurationRef


class _InferenceHead(BaseModel):
    """The configuration reference and lifecycle of a stored Inference."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    configuration_ref: RunConfigurationRef
    lifecycle: InferenceLifecycle | None = None


def configurations_in_use(records: Iterable[ActorStateStoredRecord]) -> frozenset[str]:
    """The digests of the configurations of the unfinished Runs."""

    digests: set[str] = set()
    for record in records:
        if record.partition is CONTEXT_RUN.partition:
            run = _RunHead.model_validate_json(record.payload_json)
            if run.phase not in SETTLED_RUN_PHASES:
                digests.add(run.configuration_ref.sha256)
        elif record.partition is CONTEXT_INFERENCE_ADMISSION.partition:
            inference = _InferenceHead.model_validate_json(record.payload_json)
            if (
                inference.lifecycle is not None
                and inference.lifecycle.phase is InferencePhase.QUEUED
            ):
                digests.add(inference.configuration_ref.sha256)
    return frozenset(digests)


__all__ = ["configurations_in_use"]
