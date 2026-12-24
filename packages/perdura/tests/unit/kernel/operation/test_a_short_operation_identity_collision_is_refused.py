from __future__ import annotations

import pytest
from perdura.abi.execution.syscall import (
    OperationPhase,
    OperationRecord,
    OperationState,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
)
from perdura.primitive.object_identity import ObjectKind, is_short_object_id
from perdura.primitive.operation_identity import derive_operation_id


def _operation(operation_id: str, step_id: str) -> OperationRecord:
    return OperationRecord(
        context_id=ContextId("context"),
        run_id=RunId("run"),
        operation_id=OperationId(operation_id),
        origin=StepOperationOrigin(step_id=StepId(step_id)),
        request=SyscallRequest(
            name=SyscallName("web.request"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId(f"requested-{step_id}"),
        requested_at=OccurredAt(1),
        deadline_at=None,
        phase=OperationPhase.EXECUTING,
    )


def test_a_second_operation_with_a_stored_short_identity_is_refused() -> None:
    identity = derive_operation_id(step_id="step-one", operation_ordinal=2)
    assert is_short_object_id(identity, ObjectKind.OPERATION)
    state = OperationState(operations=(_operation(identity, "step-one"),))

    with pytest.raises(ValueError, match="unique OperationIds"):
        OperationState(operations=(*state.operations, _operation(identity, "step-two")))

    assert state.get(OperationId(identity)) is not None
    assert len(state.operations) == 1
