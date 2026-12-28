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


#: Withdrawn from the run's tool-doc snapshot when ``effect_settlement`` is off.
#: No taught passage uses this name. Projections read it; settlement does not.
EFFECT_SETTLEMENT_SURFACE = "runtime.effect_settlement"

#: The clause a started Step's interruption sentence adds after the recorded count.
EFFECT_UNCERTAINTY_CLAUSE = "whether its later code ran or took effect is unknown"


def projects_effect_uncertainty(
    withdrawn_modules: tuple[str, ...] | frozenset[str] | None,
) -> bool:
    """Whether Agent projections state outcome uncertainty.

    A missing snapshot is the ordinary run, which projects it. The off switch
    withdraws ``EFFECT_SETTLEMENT_SURFACE`` and leaves every other fact.
    """

    if withdrawn_modules is None:
        return True
    return EFFECT_SETTLEMENT_SURFACE not in withdrawn_modules


def without_effect_uncertainty_clause(sentence: str) -> str:
    """Drop only the uncertainty clause from one interruption sentence."""

    marker = f"; {EFFECT_UNCERTAINTY_CLAUSE}"
    if marker not in sentence:
        return sentence
    return sentence.replace(marker, "", 1)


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
    """The Host stop prevented a Step outcome. Recovery owns the open Step."""

    @classmethod
    def matches(cls, error: Exception) -> bool:
        if isinstance(error, ExceptionGroup):
            # A sibling's independent failure still needs to be recorded.
            _, remaining = error.split(cls)
            return remaining is None
        return isinstance(error, cls)


__all__ = [
    "EFFECT_SETTLEMENT_SURFACE",
    "EFFECT_UNCERTAINTY_CLAUSE",
    "InterruptedInboxDisposition",
    "StepExecutionEvidence",
    "StepFailureOrigin",
    "StepInterruptedByHostStop",
    "StepInterruptionEvidence",
    "derive_step_execution_evidence",
    "projects_effect_uncertainty",
    "without_effect_uncertainty_clause",
]
