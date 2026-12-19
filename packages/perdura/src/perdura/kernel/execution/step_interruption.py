"""Durable execution evidence shared by hard cancellation and interrupted recovery."""

from collections.abc import Iterable, Sequence
from enum import StrEnum, unique

from perdura.abi.execution.syscall import OperationRecord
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
EFFECT_UNCERTAINTY_CLAUSE = "whether its later code ran or took effect is unknown"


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


def derive_step_execution_evidence(
    operations: Sequence[OperationRecord],
    *,
    decision: OperationRecord | None,
    outcome_unknown_operation_ids: Iterable[OperationId],
) -> StepExecutionEvidence:
    """Derive ``StepExecutionEvidence`` from operations committed under a Step.

    ``code_began`` is true exactly when ``operations`` holds an operation
    other than the Step's own ``decision``: the sandbox subprocess enforces
    ``FIRST_SANDBOX_OPERATION_ORDINAL`` as the first operation identity it can
    ever mint (``SandboxProcessContext.begin_step_identity``), unreachable
    before the Step's canonical code actually runs, so any such operation is
    proof the sandbox began running it.

    ``outcome_unknown_operation_ids`` is supplied by the caller rather than
    computed here, because which operations are genuinely outcome-unknown
    differs by context. A hard cancellation issues no per-operation
    settlement, so it reads every operation whose phase is not yet ``SETTLED``
    at the moment of cancellation (CANCELLED-STEP-001). Interrupted-Step
    recovery already knows -- from the recovery Commands it is about to emit
    in the same batch -- which operations its own pass resolves cleanly (a
    ``REQUEST_COMMITTED`` operation that never reached the runtime) and which
    remain genuinely uncertain (an ``EXECUTING`` operation that may have run).
    """

    decision_operation_id = None if decision is None else decision.operation_id
    code_operation_ids = tuple(
        operation.operation_id
        for operation in operations
        if operation.operation_id != decision_operation_id
    )
    return StepExecutionEvidence(
        code_began=bool(code_operation_ids),
        outcome_unknown_operation_ids=tuple(
            sorted(frozenset(outcome_unknown_operation_ids), key=str)
        ),
    )


class StepInterruptionEvidence(BaseModel):
    """Exact durable facts established while failing an interrupted Step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    recovered_by: RuntimeComponentId
    execution: StepExecutionEvidence
    inbox_disposition: InterruptedInboxDisposition


class StepInterruptedByHostStop(RuntimeError):
    """This Host's stop ended the Step before its code ran.

    Either the model request was retrying or in flight, so its failure is the
    stop and not the provider's answer, or the stop kept the Step's sandbox
    from starting, so the missing process is the stop and not a crash. Nothing
    is recorded for it: the Step stays open, and the next start recovers it as
    an interrupted Step, exactly like a Step lost with its process.
    """


__all__ = [
    "EFFECT_UNCERTAINTY_CLAUSE",
    "InterruptedInboxDisposition",
    "StepExecutionEvidence",
    "StepFailureOrigin",
    "StepInterruptedByHostStop",
    "StepInterruptionEvidence",
    "derive_step_execution_evidence",
]
