"""The Operation a posted Message asks for, one for each external recipient."""

from __future__ import annotations

from hashlib import sha256

from perdura.abi.execution.syscall import MessageOperationOrigin, SyscallRequest
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.delivery.models import DELIVER_MESSAGE, OutboundDelivery
from perdura.kernel.syscall.messages import SyscallRequested
from perdura.primitive.identities import ContextId, MessageId, OperationId


def send_request(
    context_id: ContextId, message_id: MessageId, delivery: OutboundDelivery
) -> tuple[MessageId, SyscallRequested]:
    """The request of one send, and the Message id of the fact that states it."""

    operation_id = _digest("delivery", message_id, delivery.endpoint_id)
    return (
        MessageId(_digest("delivery-fact", operation_id)),
        SyscallRequested(
            operation_id=OperationId(operation_id),
            context_id=context_id,
            run_id=None,
            origin=MessageOperationOrigin(message_id=message_id),
            request=SyscallRequest(
                name=DELIVER_MESSAGE,
                arguments={},
                result_authority=MessageAuthority.RUNTIME,
            ),
            deadline_at=None,
            host_handle_source_operation_id=None,
            delivery=delivery,
        ),
    )


def _digest(domain: str, *parts: str) -> str:
    return sha256("\x00".join((domain, *parts)).encode()).hexdigest()


__all__ = ["send_request"]
