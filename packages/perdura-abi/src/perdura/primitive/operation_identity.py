"""Deterministic OperationId hashing from committed step identity."""

from __future__ import annotations

from perdura.primitive.hash import sha256_hex
from perdura.primitive.object_identity import ObjectKind, short_id_from_digest

OPERATION_ID_ALGORITHM_VERSION = 1
DECISION_OPERATION_ORDINAL = 1
FIRST_SANDBOX_OPERATION_ORDINAL = 2


def derive_operation_id(*, step_id: str, operation_ordinal: int) -> str:
    if step_id.strip() == "":
        raise ValueError("derive_operation_id.step_id: expected non-empty StepId")
    if operation_ordinal < 1:
        raise ValueError(
            "derive_operation_id.operation_ordinal: expected one-based ordinal; "
            f"actual={operation_ordinal}"
        )
    return short_id_from_digest(
        ObjectKind.OPERATION,
        sha256_hex(f"step_id={step_id}\noperation_ordinal={operation_ordinal}"),
    )


__all__ = [
    "DECISION_OPERATION_ORDINAL",
    "FIRST_SANDBOX_OPERATION_ORDINAL",
    "OPERATION_ID_ALGORITHM_VERSION",
    "derive_operation_id",
]
