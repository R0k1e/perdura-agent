"""Which stored Run configurations a Context opens with.

The number of ended Runs only grows, so their configurations stay stored until
something asks for one of them.
"""

from __future__ import annotations

from collections.abc import Iterable

from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceLifecycle,
    InferencePhase,
)
from perdura.kernel.context.partitions.inference import CONTEXT_INFERENCE_ADMISSION
from perdura.kernel.context.partitions.legacy_execution import CONTEXT_RUN
from perdura.kernel.messaging.actor_current_state import ActorStateStoredRecord
from perdura.kernel.run.configuration_storage import RunConfigurationRef
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import RunId
from pydantic import BaseModel, ConfigDict


class _RunIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    run_id: RunId


class _RunHead(BaseModel):
    """The few facts of a stored Run this choice needs."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    phase: RunPhase
    invocation: _RunIdentity
    configuration_ref: RunConfigurationRef


class _InferenceHead(BaseModel):
    """The configuration reference and lifecycle of a stored Inference."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    origin: ContextInferenceOrigin
    configuration_ref: RunConfigurationRef
    lifecycle: InferenceLifecycle | None = None


def configurations_in_use(records: Iterable[ActorStateStoredRecord]) -> frozenset[str]:
    """The digests of the configurations of the unfinished Runs."""

    digests: set[str] = set()
    historical: list[_RunHead] = []
    native_aliases: set[RunId] = set()
    for record in records:
        if record.partition is CONTEXT_RUN.partition and CONTEXT_RUN.owns_key(
            record.record_key
        ):
            historical.append(_RunHead.model_validate_json(record.payload_json))
        elif record.partition is CONTEXT_INFERENCE_ADMISSION.partition and (
            CONTEXT_INFERENCE_ADMISSION.owns_key(record.record_key)
        ):
            inference = _InferenceHead.model_validate_json(record.payload_json)
            if inference.lifecycle is not None:
                if inference.origin.run_id is not None:
                    native_aliases.add(inference.origin.run_id)
                if inference.lifecycle.phase is InferencePhase.QUEUED:
                    digests.add(inference.configuration_ref.sha256)
    digests.update(
        run.configuration_ref.sha256
        for run in historical
        if run.invocation.run_id not in native_aliases
        and run.phase not in SETTLED_RUN_PHASES
    )
    return frozenset(digests)


__all__ = ["configurations_in_use"]
