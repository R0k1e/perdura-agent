"""The row of one Message on its way to a provider."""

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    MessageOperationOrigin,
    OperationOutcome,
    OperationPhase,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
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
    DeliveryError,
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
    error: DeliveryError | None = None,
    recipient: str = "",
) -> NativeOperationRecord:
    """The send of one Message: it waits, or ended with a receipt or an error."""

    outcome = (
        OperationOutcome.SUCCEEDED
        if receipt is not None
        else None
        if error is None
        else OperationOutcome.OUTCOME_UNKNOWN
        if error.possibly_delivered
        else OperationOutcome.FAILED
    )
    ended = outcome is not None
    name = f"send-{message}{recipient and '-' + recipient}"
    return NativeOperationRecord(
        operation_id=OperationId(name),
        context_id=context_id,
        run_id=None,
        origin=MessageOperationOrigin(message_id=MessageId(message)),
        request=SyscallRequest(
            name=SyscallName("message.deliver"),
            arguments={},
            result_authority=MessageAuthority.RUNTIME,
        ),
        request_message_id=MessageId(f"{name}:requested"),
        requested_at=OccurredAt(1.0),
        deadline_at=None,
        phase=OperationPhase.SETTLED if ended else OperationPhase.REQUEST_COMMITTED,
        outcome=outcome,
        result=None
        if receipt is None
        else SyscallResult(
            value=ProviderReceipt(receipt_id=receipt).model_dump(mode="json")
        ),
        error=None
        if error is None
        else SyscallError(
            category=SyscallErrorCategory.EXTERNAL,
            code=SyscallErrorCode(error.category.value),
            developer=DeveloperDiagnostic(summary=error.detail),
            agent_sentence="The Message was not sent.",
            details=error.model_dump(mode="json"),
        ),
        terminal_message_id=MessageId(f"{name}:settled") if ended else None,
        terminal_at=OccurredAt(2.0) if ended else None,
        host_handle_source_operation_id=None,
        delivery=OutboundDelivery(
            endpoint_id=endpoint_id, provider_target=target, activation=activation
        ),
    )


__all__ = ["message_send"]
