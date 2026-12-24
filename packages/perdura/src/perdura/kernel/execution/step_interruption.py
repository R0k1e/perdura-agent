"""Durable execution evidence shared by hard cancellation and interrupted recovery."""

from enum import StrEnum, unique

from perdura.primitive.identities import OperationId, RuntimeComponentId
from pydantic import BaseModel, ConfigDict, field_validator


@unique
class StepFailureOrigin(StrEnum):
    LIVE = "live"
    RUNTIME_INTERRUPTED = "runtime_interrupted"


@unique
class InterruptedInboxDisposition(StrEnum):
    REQUEUED = "requeued"
    RETAINED_IN_PRIOR_TURN = "retained_in_prior_turn"


#: The clause a started Step's interruption sentence adds after the recorded count.


class StepExecutionEvidence(BaseModel):
    """Host-computable facts about how far a Step's code reached.

    Shared by hard cancellation (``CANCELLED-STEP-001``) and interrupted-Step
    recovery: one model, one shape, for "this Step's code began executing"
    and "these operations have an unknown outcome".
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    code_began: bool
    outcome_unknown_operation_ids: tuple[OperationId, ...]

    @field_validator("outcome_unknown_operation_ids")
    @classmethod
    def _require_ordered_unique_operation_ids(
        cls,
        value: tuple[OperationId, ...],
    ) -> tuple[OperationId, ...]:
        expected = tuple(sorted(frozenset(value), key=str))
        if value != expected:
            raise ValueError(
                "StepExecutionEvidence.outcome_unknown_operation_ids: "
                f"expected ordered unique ids; actual={value!r}"
            )
        return value


class StepInterruptionEvidence(BaseModel):
    """Exact durable facts established while failing an interrupted Step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    recovered_by: RuntimeComponentId
    execution: StepExecutionEvidence
    inbox_disposition: InterruptedInboxDisposition


__all__ = [
    "InterruptedInboxDisposition",
    "StepExecutionEvidence",
    "StepFailureOrigin",
    "StepInterruptionEvidence",
]
