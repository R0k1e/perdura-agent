"""The outbound sends of a Context, read from its current Operations."""

from __future__ import annotations

from dataclasses import dataclass

from perdura.abi.execution.syscall import (
    MessageOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
)
from perdura.kernel.delivery.models import (
    DeliveryError,
    OutboundDelivery,
    ProviderReceipt,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.primitive.identities import MessageId


@dataclass(frozen=True, slots=True)
class Send:
    """One Message on its way to one external recipient."""

    operation: NativeOperationRecord
    message_id: MessageId
    delivery: OutboundDelivery

    @property
    def settled(self) -> bool:
        return self.operation.outcome is not None

    @property
    def delivered(self) -> bool:
        return self.operation.outcome is OperationOutcome.SUCCEEDED

    @property
    def receipt(self) -> ProviderReceipt | None:
        result = self.operation.result
        return None if result is None else ProviderReceipt.model_validate(result.value)

    @property
    def error(self) -> DeliveryError | None:
        """Why it ended, or why its latest attempt failed."""

        error = self.operation.error
        if error is None:
            return self.delivery.last_error
        return DeliveryError.model_validate(error.details)

    @property
    def progress(self) -> str:
        """The word a Message Handle shows for it."""

        if self.settled:
            return "succeeded" if self.delivered else "abandoned"
        if self.operation.phase is OperationPhase.EXECUTING:
            return "attempting"
        return "retry_wait" if self.delivery.attempts else "pending"


def send_of(operation: OperationRecord | None) -> Send | None:
    """The send this Operation is, None for every other call."""

    if not isinstance(operation, NativeOperationRecord) or operation.delivery is None:
        return None
    origin = operation.origin
    if not isinstance(origin, MessageOperationOrigin):
        raise ValueError("An outbound send belongs to its Message")
    return Send(operation, origin.message_id, operation.delivery)


__all__ = ["Send", "send_of"]
