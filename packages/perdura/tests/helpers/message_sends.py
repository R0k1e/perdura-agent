"""The row of one Message on its way to a provider."""

from perdura.abi.execution.syscall import (
    MessageOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallName,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
    ProviderTarget,
)
from perdura.kernel.delivery.models import (
    GreetedActivation,
    OutboundDelivery,
    ProviderReceipt,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
)

from helpers.context_store import CONTEXT
from helpers.conversation_rows import CHAT

_CHAT_TARGET = ImDeliveryTarget(
    kind=DeliveryTargetKind.IM,
    provider="slack",
    chat_id="chat",
    profile_id=None,
    profile_owner=None,
    binding=HostControlDeliveryBinding(),
)


def message_send(
    message: str,
    *,
    context_id: ContextId = CONTEXT,
    endpoint_id: EndpointId = CHAT,
    target: ProviderTarget = _CHAT_TARGET,
    activation: GreetedActivation | None = None,
    receipt: str | None = None,
) -> NativeOperationRecord:
    """The send of one Message, delivered once it has a receipt."""

    sent = receipt is not None
    return NativeOperationRecord(
        operation_id=OperationId(f"send-{message}"),
        context_id=context_id,
        run_id=None,
        origin=MessageOperationOrigin(message_id=MessageId(message)),
        request=SyscallRequest(
            name=SyscallName("message.deliver"),
            arguments={},
            result_authority=MessageAuthority.RUNTIME,
        ),
        request_message_id=MessageId(f"send-{message}:requested"),
        requested_at=OccurredAt(1.0),
        deadline_at=None,
        phase=OperationPhase.SETTLED if sent else OperationPhase.REQUEST_COMMITTED,
        outcome=OperationOutcome.SUCCEEDED if sent else None,
        result=None
        if receipt is None
        else SyscallResult(
            value=ProviderReceipt(receipt_id=receipt).model_dump(mode="json")
        ),
        terminal_message_id=MessageId(f"send-{message}:settled") if sent else None,
        terminal_at=OccurredAt(2.0) if sent else None,
        host_handle_source_operation_id=None,
        delivery=OutboundDelivery(
            endpoint_id=endpoint_id, provider_target=target, activation=activation
        ),
    )


__all__ = ["message_send"]
