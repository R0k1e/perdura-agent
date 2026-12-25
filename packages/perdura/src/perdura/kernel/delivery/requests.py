"""The Operation a posted Message asks for, one for each external recipient."""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.execution.syscall import (
    MessageOperationOrigin,
    OperationPhase,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.delivery.models import DELIVER_MESSAGE, OutboundDelivery
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, OperationId


def send_request(
    context_id: ContextId,
    message_id: MessageId,
    delivery: OutboundDelivery,
    *,
    at: OccurredAt,
) -> NativeOperationRecord:
    """The Operation of one send, as its Message asks for it."""

    operation_id = _digest("delivery", message_id, delivery.endpoint_id)
    return NativeOperationRecord(
        operation_id=OperationId(operation_id),
        context_id=context_id,
        run_id=None,
        host_handle_source_operation_id=None,
        origin=MessageOperationOrigin(message_id=message_id),
        request=SyscallRequest(
            name=DELIVER_MESSAGE,
            arguments={},
            result_authority=MessageAuthority.RUNTIME,
        ),
        request_message_id=MessageId(_digest("delivery-fact", operation_id)),
        requested_at=at,
        deadline_at=None,
        phase=OperationPhase.REQUEST_COMMITTED,
        delivery=delivery,
    )


def _digest(domain: str, *parts: str) -> str:
    return sha256("\x00".join((domain, *parts)).encode()).hexdigest()


__all__ = ["send_request"]
