"""Single admission boundary for Python values and Resource Handles."""

from __future__ import annotations

from perdura.abi.execution.python_value import HandleResultRef, PythonResultRef
from perdura.kernel.execution.python_value import (
    PythonValueGraph,
    PythonValueProducer,
    PythonValueRepository,
    PythonValueSlot,
)
from perdura.primitive.identities import ContextId, OccurredAt, RunId


def admit_python_result(
    value: PythonValueGraph | HandleResultRef,
    *,
    repository: PythonValueRepository,
    producer: PythonValueProducer,
    slot: PythonValueSlot,
    created_at: OccurredAt,
    owner_context_id: ContextId,
    owner_run_id: RunId,
) -> PythonResultRef:
    """Store an ordinary value graph or retain one Handle's public identity."""

    if isinstance(value, HandleResultRef):
        return value.model_copy(
            update={
                "owner_context_id": owner_context_id,
                "owner_run_id": owner_run_id,
            }
        )
    return repository.write(
        value,
        producer=producer,
        slot=slot,
        created_at=created_at,
    )


__all__ = ["admit_python_result"]
