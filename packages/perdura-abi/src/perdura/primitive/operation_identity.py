"""Deterministic OperationId hashing from committed step identity."""

from __future__ import annotations

from perdura.primitive.hash import sha256_hex
from perdura.primitive.object_identity import ObjectKind, short_id_from_digest

OPERATION_ID_ALGORITHM_VERSION = 1
DECISION_OPERATION_ORDINAL = 1
FIRST_SANDBOX_OPERATION_ORDINAL = 2


def _identity_digest(*, step_id: str, operation_ordinal: int) -> str:
    if step_id.strip() == "":
        raise ValueError("derive_operation_id.step_id: expected non-empty StepId")
    if operation_ordinal < 1:
        raise ValueError(
            "derive_operation_id.operation_ordinal: expected one-based ordinal; "
            f"actual={operation_ordinal}"
        )
    return sha256_hex(f"step_id={step_id}\noperation_ordinal={operation_ordinal}")


def derive_operation_id(*, step_id: str, operation_ordinal: int) -> str:
    return short_id_from_digest(
        ObjectKind.OPERATION,
        _identity_digest(step_id=step_id, operation_ordinal=operation_ordinal),
    )


def decision_operation_ids(step_id: str) -> tuple[str, str]:
    """The ids a Step's decision may be recorded under, the current one first.

    Releases before short ids recorded the whole digest.
    """

    digest = _identity_digest(
        step_id=step_id, operation_ordinal=DECISION_OPERATION_ORDINAL
    )
    return short_id_from_digest(ObjectKind.OPERATION, digest), digest


__all__ = [
    "DECISION_OPERATION_ORDINAL",
    "FIRST_SANDBOX_OPERATION_ORDINAL",
    "OPERATION_ID_ALGORITHM_VERSION",
    "decision_operation_ids",
    "derive_operation_id",
]
