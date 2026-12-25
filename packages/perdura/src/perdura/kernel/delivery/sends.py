"""The outbound sends of a Context, read from its current Operations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from perdura.abi.execution.syscall import (
    MessageOperationOrigin,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
)
from perdura.abi.plugin.endpoint import DASHBOARD_PLATFORM
from perdura.kernel.communication.models import (
    ImEndpointDescriptor,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.delivery.models import (
    DeliveryError,
    OutboundDelivery,
    ProviderReceipt,
)
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.primitive.derived_index import DerivedIndex
from perdura.primitive.identities import MessageId, OperationId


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


def sends(operations: NativeOperationState) -> Mapping[OperationId, Send]:
    """Every send, in the order the Messages were posted."""

    return _SENDS.of(
        operations,
        lambda: {
            operation.operation_id: send
            for operation in operations.operations
            if (send := send_of(operation)) is not None
        },
    )


_SENDS: DerivedIndex[NativeOperationState, Mapping[OperationId, Send]] = DerivedIndex()


def open_sends(operations: NativeOperationState) -> tuple[Send, ...]:
    """The sends that have not ended, in the order the Messages were posted."""

    return _OPEN.of(
        operations,
        lambda: tuple(send for send in sends(operations).values() if not send.settled),
    )


_OPEN: DerivedIndex[NativeOperationState, tuple[Send, ...]] = DerivedIndex()


def sends_of(
    operations: NativeOperationState, message_id: MessageId
) -> tuple[Send, ...]:
    """The sends of one Message, one for each external recipient."""

    def build() -> Mapping[MessageId, tuple[Send, ...]]:
        grouped: dict[MessageId, tuple[Send, ...]] = {}
        for send in sends(operations).values():
            grouped[send.message_id] = (*grouped.get(send.message_id, ()), send)
        return grouped

    return _BY_MESSAGE.of(operations, build).get(message_id, ())


_BY_MESSAGE: DerivedIndex[
    NativeOperationState, Mapping[MessageId, tuple[Send, ...]]
] = DerivedIndex()


def shown_on_dashboard(
    communication: CommunicationState, posted: PostedCommunicationMessage
) -> bool:
    """Whether a Dashboard reads this Message, which storing it delivered."""

    return any(
        membership.channel_id == posted.channel_id
        and membership.endpoint_id != posted.sender_endpoint_id
        and isinstance(
            descriptor := communication.endpoint(
                membership.endpoint_id
            ).endpoint.descriptor,
            ImEndpointDescriptor,
        )
        and descriptor.platform == DASHBOARD_PLATFORM
        for membership in communication.memberships
    )


__all__ = ["Send", "open_sends", "send_of", "sends", "sends_of", "shown_on_dashboard"]
